# GeoNavigator

**GeoNavigator** 是一个面向地理科学数据获取场景的智能下载助手，以大语言模型为核心驱动，通过浏览器自动化、FTP 协议、HTTP 直链等多种方式，完成从数据发现、登录认证、交互操作到文件下载与完整性验证的全流程自动化任务。

---

## 核心特性

**空间感知 DOM 观测**：系统不依赖截图，而是通过多遍 DOM 扫描，为每个可交互元素附加包围盒坐标、视口可见性、祖先语义上下文、拓扑空间提示等结构化字段，使纯文本语言模型具备精准的页面空间感知能力。

**多模型统一接入**：通过 OpenAI 兼容接口接入 DeepSeek、GLM-4、通义千问、豆包等国内主流模型，支持运行时热切换，无需重启。

**文本 SOP 自学习**：智能体在每次任务成功完成后，自动将操作轨迹提炼为自然语言操作指南，并按域名持久化存储，下次访问同一网站时自动注入作为参考，持续积累操作经验。

**凭证与记忆管理**：长期记忆系统以 JSON 文件持久化存储登录凭证与操作指南，任务开始时自动检索并注入，无需用户重复输入账号密码。

**弹窗感知双层配额**：DOM 扫描采用弹窗层（最多 50 个元素）与页面主体层（最多 250 个元素）分层配额机制，确保下载面板、对话框等浮层内的关键元素不会被页面主体元素挤出。

**验证码自动处理**：支持滑块拼图验证码的自动识别与拖拽操作，以及通过输入框反向探测的图形验证码定位。

**数据完整性验证**：下载完成后自动生成 `verify_data.py` 脚本，对 HDF、HDF5、NetCDF 等地球科学格式文件进行读取验证，确认时空属性符合预期后方输出任务成功结论。

---

## 项目结构

```
.
├── agent.py            # 智能体核心：模型注册表、对话主循环、SOP 提炼引擎
├── browser_manager.py  # 浏览器管理：空间感知 DOM 扫描、截图、验证码处理
├── browser_router.py   # 工具路由：将 browser tool action 分发到 BrowserManager
├── tool_executor.py    # 工具执行层：HTTP/FTP 下载、文件操作、代码执行
├── tool_schemas.py     # 工具 JSON Schema 定义（OpenAI Function Calling 格式）
├── action_runner.py    # 技能序列执行器：顺序执行 Playwright 操作步骤
├── memory.py           # 记忆管理：长期持久化存储与短期会话缓存
├── task_manager.py     # 任务目录管理：按时间戳创建隔离目录、记录下载元数据
├── downloads/          # 默认下载目录（自动创建）
├── workspace/          # 工作区目录，用于临时脚本与中间文件（自动创建）
└── geonavigator_memory.json  # 长期记忆文件（自动创建）
```

---

## 安装

**环境要求**：Python 3.10 及以上，Node.js（Playwright 依赖）。

```bash
# 克隆仓库
git clone <repo_url>
cd geonavigator

# 安装 Python 依赖
pip install openai playwright aiohttp aiofiles beautifulsoup4 python-dotenv h5py netCDF4

# 安装 Playwright 浏览器内核
playwright install chromium
```

---

## 配置

在项目根目录创建 `.env` 文件，填入所需模型的 API Key（至少配置一个）：

```dotenv
# ── 模型 API Key（至少配置一个） ──────────────────────────────────────
DEEPSEEK_API_KEY=your_deepseek_api_key
GLM_API_KEY=your_glm_api_key
QWEN_API_KEY=your_qwen_api_key
DOUBAO_API_KEY=your_doubao_api_key

# ── 默认使用的模型提供商（可选，默认 glm） ─────────────────────────────
# 可选值: deepseek | glm | qwen3-max | qwen3.5-plus | doubao
GEOAGENT_DEFAULT_PROVIDER=glm

# ── 代理设置（可选，访问国际数据源时建议开启） ───────────────────────────
GEOAGENT_PROXY_ENABLED=false
GEOAGENT_PROXY_URL=http://127.0.0.1:7897

# ── 目录配置（可选，以下为默认值） ─────────────────────────────────────
GEOAGENT_DOWNLOAD_DIR=./downloads
GEOAGENT_WORKSPACE_DIR=./workspace
GEOAGENT_MEMORY_FILE=./geonavigator_memory.json

# ── 上下文与推理参数（可选） ────────────────────────────────────────────
GEOAGENT_MAX_TOOL_ROUNDS=40
GEOAGENT_MAX_TOKENS=4096
GEOAGENT_TEMPERATURE=0.7
GEOAGENT_MAX_CONTEXT_TOKENS=0      # 0 表示使用模型默认上下文长度
GEOAGENT_CONTEXT_RESERVE=8000      # 为系统提示词预留的 token 数
```

### 支持的模型

| 键值 | 模型 | 提供商 | 上下文长度 |
|------|------|--------|-----------|
| `deepseek` | DeepSeek-V3 | DeepSeek | 128K |
| `glm` | GLM-4-Plus | 智谱清言 | 128K |
| `qwen3-max` | Qwen3-Max | 阿里云百炼 | 128K |
| `qwen3.5-plus` | Qwen3.5-Plus | 阿里云百炼 | 256K |
| `doubao` | Doubao-Pro | 字节跳动火山引擎 | 32K |

---

## 快速上手

```python
import asyncio
from agent import GeoNavigator, AgentConfig

async def main():
    config = AgentConfig.from_env()
    agent = GeoNavigator(config)

    # 流式对话
    response = await agent.chat(
        "请帮我从 NASA Earthdata 下载 2023 年 1 月的 MODIS Terra 地表反射率数据（MOD09GA），"
        "空间范围限定在中国大陆区域。",
        on_token=lambda t: print(t, end="", flush=True)
    )

    await agent.close()

asyncio.run(main())
```

**同步接口**（适合脚本或 REPL 使用）：

```python
from agent import SyncGeoNavigator

agent = SyncGeoNavigator()
response = agent.chat("帮我下载 SRTM 30m 全球高程数据的北京区块。")
agent.close()
```

### 多轮对话与任务管理

```python
async def main():
    agent = GeoNavigator()

    # 开始一个具名任务（会在 downloads/ 下创建独立子目录）
    agent.start_new_task("MODIS_LST_202301")

    # 第一轮：提供凭证
    await agent.chat("我的 Earthdata 账号是 user@example.com，密码是 MyPassword123")

    # 第二轮：发布下载指令
    await agent.chat("现在请下载 MOD11A1 2023-01-15 的 h27v05 瓦片")

    # 切换模型
    agent.switch_model("deepseek")

    await agent.close()
```

---

## 可用工具

智能体可调用以下工具完成任务：

| 工具 | 功能 |
|------|------|
| `browser` | 统一浏览器控制：导航、空间感知 DOM 快照、元素交互、滑块验证码、文件上传、PDF 导出、标签页管理等 |
| `web_search` | 搜索引擎检索，发现数据集主页与下载入口 |
| `web_fetch` | 直接获取指定 URL 的页面文本或 HTML 内容 |
| `download` | HTTP/HTTPS 文件直链下载，支持断点续传和进度追踪 |
| `ftp_download` | 单文件 FTP 下载（后台异步执行） |
| `ftp_download_dir` | FTP 目录递归批量下载，支持文件名通配符过滤 |
| `ftp_list` | 列出 FTP 服务器目录结构 |
| `exec` | 在宿主机执行 Shell 命令或 Python 脚本（含 h5py/netCDF4 数据验证） |
| `read_file` | 读取本地文件内容 |
| `write_file` | 写入或追加文件（用于生成验证脚本等） |
| `list_dir` | 列出本地目录，确认下载结果 |
| `geo_catalog` | 内置地理数据目录检索（高程、矢量、卫星、气候、海洋等类别） |
| `memory_store` | 持久化存储凭证或操作指南 |
| `memory_recall` | 检索已存储的凭证或历史 SOP |
| `memory_delete` | 删除指定记忆条目 |
| `task_summary` | 生成当前任务的下载清单摘要（含文件大小、来源、耗时） |
| `get_datetime` | 获取当前日期时间 |
| `captcha_detect` | 检测页面中是否存在验证码 |
| `captcha_solve` | 自动求解滑块拼图验证码 |

### `browser` 工具核心动作

```python
# 导航
browser(action="navigate", url="https://earthdata.nasa.gov")

# 获取空间感知 DOM 快照
browser(action="snapshot")

# 聚焦扫描弹窗内元素（避免配额被主体元素占满）
browser(action="snapshot", focus_selector='[role="dialog"]')

# 点击元素（ref 来自快照结果）
browser(action="act", ref="e5", action_type="click")

# 在输入框中填写文本
browser(action="act", ref="e3", action_type="fill", text="关键词")

# 按下回车触发搜索
browser(action="act", ref="e3", action_type="press", key="Enter")

# 点击并捕获原生文件下载
browser(action="click_download", ref="e12")

# 自动处理滑块验证码
browser(action="slide_captcha", slider_ref="e8")

# 滚动页面
browser(action="scroll", direction="down", amount=500)
```

---

## 空间感知 DOM 字段说明

每次 `snapshot` 返回的 `elements` 字典中，每个元素包含以下字段：

| 字段 | 说明 | 示例 |
|------|------|------|
| `ref` | 元素引用编号（每次快照后失效） | `"e1"` |
| `role` | 元素类型 | `"button"` / `"input_text"` / `"link"` |
| `name` | 元素文字或推断语义 | `"[下载] ← MOD09GA.h27v05.hdf"` |
| `position` | 包围盒坐标 `(x,y) 宽x高` | `"(120,340) 96x32"` |
| `visibility` | 视口可见状态 | `"visible"` / `"below_viewport"` |
| `context` | 祖先语义路径 | `"dialog>form"` / `"nav>header"` |
| `spatial_hint` | 相对地标的方向描述 | `"位于[搜索框]的右侧"` |
| `row_context` | 同行其他单元格文本（表格内） | `"MOD09GA \| 2023-01-15 \| 500m"` |
| `column` | 所在列的表头文本（表格内） | `"下载"` |
| `has_bg` | 是否有醒目背景色（CTA 按钮） | `true` |
| `bold` | 是否加粗 | `true` |
| `href` | 链接地址（链接类型） | `"https://..."` |

---

## 记忆与 SOP 系统

**凭证存储**（智能体自动执行，也可手动触发）：

```
请帮我记住 Earthdata 的账号：用户名 user@example.com，密码 MyPassword123
```

智能体会将凭证以 `key="earthdata.nasa.gov_credential"` 存入长期记忆，下次访问 NASA 相关网站时自动调取。

**SOP 自动提炼**：任务成功完成后，系统自动将本次操作轨迹提炼为自然语言操作指南，存入 `geoagent_memory.json`，并在下次访问同一域名时注入提示词。仓库提供空模板 `geoagent_memory.example.json`；实际记忆文件可能包含凭证，因此不会提交到 Git。

人工专家 SOP 采用 `sops/{域名}.md` 文件，优先级高于自动提炼的历史经验指南。仓库已提供 NASA Earthdata Search、TPDC、GsCloud、ScienceDB、GADM、WorldClim 和 Natural Earth 七个实验平台的专家经验文件。

---

## 消融实验支持

系统提供三个独立开关，用于控制变量实验：

```python
agent = GeoNavigator()

agent.som_enabled = False      # 关闭空间感知 DOM（不生成 position/context/spatial_hint 等字段）
agent.memory_enabled = False   # 关闭凭证与 SOP 记忆（memory_store/recall 不可用）
agent.sop_enabled = False      # 关闭 SOP 注入（不加载人工专家规范和历史经验指南）
```

---

## 运行时安全边界

`exec` 工具默认关闭。启用后，Python 数据验证命令仅在一次性 Docker/Podman 容器中运行，不会回退到宿主机 Shell。容器默认断网、使用非 root 用户和只读根文件系统，仅挂载当前任务目录，并限制 CPU、内存、进程数和执行时间。构建镜像与配置方法见 [sandbox/README.md](sandbox/README.md)。

---

## 注意事项

- `ref` 编号（如 `e1`、`e2`）在每次 `click`、`navigate`、`scroll` 操作后自动失效，必须重新调用 `snapshot` 获取新的编号。`fill`、`type`、`press`、`hover` 操作不会使 ref 失效。
- 搜索框填写内容后，必须使用 `press Enter` 触发搜索，不得点击搜索框旁边的图标或按钮（这些在部分网站上实为外部链接）。
- 下载大文件时，FTP 下载在后台异步执行，可通过 `task_summary` 查看进度。
- 访问 NASA Earthdata、ESA Copernicus 等国际数据源时，建议在 `.env` 中配置代理。

---

## 许可证

MIT License
