# GeoNavigator

GeoNavigator 是一个面向地球系统科学数据获取任务的浏览器智能体。用户以自然语言描述数据集、时间、空间范围和文件要求，系统调用语言模型规划操作，并通过浏览器、HTTP 或 FTP 完成检索、下载和本地文件检查。

本项目主要用于跨平台、低频或交互步骤较多的数据获取任务。对于已经提供稳定 API 或 SDK 的重复下载和大批量任务，优先使用平台的程序化接口通常更合适。

## 功能范围

- 使用 Playwright 操作公开数据门户，支持导航、表单填写、标签页切换和下载事件捕获。
- 将当前页面的可交互元素转换为空间感知 DOM，供纯文本语言模型判断页面状态。
- 支持 HTTP、FTP 和浏览器触发的文件下载，并按任务隔离下载目录。
- 提供常见地球科学文件格式的基础检查，包括 HDF4、HDF5、NetCDF、GeoTIFF、GRIB、GeoJSON、GeoPackage、CSV 和 ZIP/Shapefile。
- 按站点加载人工编写的经验文件，并保存成功轨迹提炼出的可复用经验。
- 支持多个 OpenAI 兼容模型接口，运行期间可在前端切换模型。
- 提供请求限速、域名限制、敏感信息日志脱敏和可选的容器脚本验证。

## 项目结构

```text
.
|-- agent.py                    # 模型配置、任务循环和上下文管理
|-- browser_manager.py          # 浏览器会话和空间感知 DOM 提取
|-- browser_router.py           # 浏览器动作分发
|-- tool_executor.py            # 下载、文件、记忆和验证工具
|-- tool_schemas.py             # 模型可调用的工具定义
|-- action_runner.py            # Playwright 动作序列执行
|-- memory.py                   # 长期记忆和会话状态
|-- task_manager.py             # 任务目录与下载记录
|-- sandbox_runtime.py          # Docker/Podman 容器执行边界
|-- web_ui.py                   # Gradio 界面
|-- sops/                       # 平台经验文件
|-- sandbox/                    # 容器镜像和运行说明
|-- downloads/                  # 下载目录，运行时创建
|-- workspace/                  # 临时工作目录，运行时创建
|-- geoagent_memory.example.json
|-- .env.example
`-- requirements.txt
```

## 安装

环境要求：Python 3.9 或更高版本。容器脚本验证为可选功能，仅在启用时需要 Docker 或 Podman。

```bash
git clone https://github.com/Beidao-k/GeoNavigator.git
cd GeoNavigator

python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
# source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

## 配置

复制示例配置并填写至少一个模型服务的 API Key：

```bash
# Windows PowerShell
Copy-Item .env.example .env

# Linux/macOS
# cp .env.example .env
```

常用配置如下：

```dotenv
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat

OPENAI_API_KEY=
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini

GLM_API_KEY=
QWEN_API_KEY=
DOUBAO_API_KEY=

AI302_API_KEY=
AI302_BASE_URL=https://api.302ai.cn/v1

GEOAGENT_DEFAULT_PROVIDER=deepseek
GEOAGENT_MAX_TOOL_ROUNDS=60
GEOAGENT_DOWNLOAD_DIR=downloads
GEOAGENT_WORKSPACE_DIR=workspace
GEOAGENT_MEMORY_FILE=geoagent_memory.json

GEOAGENT_PROXY_ENABLED=false
GEOAGENT_PROXY_URL=http://127.0.0.1:7897
```

完整配置见 [`.env.example`](.env.example)。`.env` 和实际记忆文件可能包含密钥或登录凭证，不应提交到版本库。

图形验证码识别使用 YesCaptcha 时，还需设置 `YESCAPTCHA_CLIENT_KEY`。未配置该密钥或目标平台不允许自动处理时，应由用户完成人工验证。

### 模型配置键

| `GEOAGENT_DEFAULT_PROVIDER` | 默认模型 | 主要配置变量 |
|---|---|---|
| `deepseek` | DeepSeek-V3 | `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL` |
| `gpt-4o-mini` | GPT-4o mini | `OPENAI_API_KEY`、`OPENAI_MODEL` |
| `glm` | GLM-4-Plus | `GLM_API_KEY`、`GLM_MODEL` |
| `qwen3-max` | Qwen3-Max | `QWEN_API_KEY`、`QWEN_MODEL` |
| `qwen3.5-plus` | Qwen3.5-Plus | `QWEN_API_KEY`、`QWEN35_MODEL` |
| `doubao` | Doubao-Pro | `DOUBAO_API_KEY`、`DOUBAO_MODEL` |
| `mistral-large-302` | Mistral Large | `AI302_API_KEY`、`AI302_MISTRAL_MODEL` |
| `claude-sonnet-5` | Claude Sonnet | `AI302_API_KEY`、`AI302_CLAUDE_SONNET_MODEL` |
| `claude-opus-4.8` | Claude Opus | `AI302_API_KEY`、`AI302_CLAUDE_OPUS_MODEL` |
| `claude-haiku-4.5` | Claude Haiku | `AI302_API_KEY`、`AI302_CLAUDE_HAIKU_MODEL` |

模型名称和可用性由对应服务商决定。如服务商调整模型 ID，应在 `.env` 中覆盖默认值。

## 启动界面

```bash
python web_ui.py
```

默认地址为 `http://127.0.0.1:7860`。可通过 `GEOAGENT_UI_HOST` 和 `GEOAGENT_UI_PORT` 修改监听地址和端口。

## 使用说明

### 1. 选择模型

启动界面后，从左侧模型列表选择已配置的模型。模型切换只影响后续请求，不会清除当前任务目录和长期记忆。不同模型对工具调用格式、长上下文和页面状态跟踪的处理存在差异，使用新模型时建议先完成一个小规模任务。

### 2. 编写任务描述

任务中应尽量给出以下信息：

- 数据平台或数据集名称；
- 产品名称、缩写或版本；
- 时间范围和空间范围；
- 文件格式、分辨率或变量要求；
- 需要下载的文件数量；
- 是否允许登录、验证码处理或跳转到关联域名。

示例：

```text
从 NASA Earthdata Search 下载 MOD09GA 产品中覆盖中国区域、日期为
2023-01-15 的第一个 HDF 文件。下载后检查文件格式和时间信息。
```

任务描述应直接说明目标，不需要预先编写浏览器操作步骤。若同名产品较多，提供产品短名、版本和时间条件可以减少误选。

### 3. 观察执行过程

语言模型每轮只接收当前任务信息、最新页面观测和必要的经验内容，并据此选择工具。界面会显示浏览器动作、下载状态和验证结果。遇到以下情况时应由用户确认或接管：

- 平台条款不允许自动访问；
- 登录、授权或验证码需要人工处理；
- 页面跳转到未预期的站点；
- 下载文件、数据版本或空间范围与任务要求不一致；
- 模型重复操作或接近最大工具调用轮数。

### 4. 查看结果

每个任务在 `downloads/` 下使用独立目录。最终结果应至少核对文件名、文件大小、可读性和关键元数据。内置验证用于发现空文件、网页错误响应、压缩包损坏和常见格式读取异常，但不能替代领域质量控制。

### 5. 在代码中调用

```python
import asyncio

from agent import AgentConfig, GeoNavigator


async def main():
    agent = GeoNavigator(AgentConfig.from_env())
    try:
        result = await agent.chat(
            "从 WorldClim 下载 2.5 arc-minute 分辨率的月平均降水数据。"
        )
        print(result)
    finally:
        await agent.close()


asyncio.run(main())
```

同步调用可使用 `SyncGeoNavigator`：

```python
from agent import SyncGeoNavigator

agent = SyncGeoNavigator()
try:
    print(agent.chat("从 GADM 下载韩国的一级行政区边界数据。"))
finally:
    agent.close()
```

## 页面观测与工具

`browser(action="snapshot")` 将当前页面转换为带引用编号的文本元素。元素信息包括角色、文本、可见状态、位置、祖先上下文，以及表格中的行列语义。模型通过引用编号执行点击、填写、选择和键盘操作。页面发生导航或结构变化后，旧引用可能失效，需要重新获取快照。

主要工具分为以下几类：

| 类别 | 工具 | 用途 |
|---|---|---|
| 浏览器 | `browser` | 导航、快照、元素操作、标签页和下载事件 |
| 网络 | `web_search`、`web_fetch` | 查找数据入口或读取页面文本 |
| 下载 | `download`、`ftp_download`、`ftp_download_dir` | HTTP 和 FTP 文件传输 |
| 文件 | `read_file`、`write_file`、`list_dir` | 任务目录内的文件操作 |
| 验证 | `validate_data_file`、`exec` | 内置格式检查和可选容器脚本验证 |
| 记忆 | `memory_store`、`memory_recall`、`memory_delete` | 凭证和操作经验管理 |
| 任务 | `task_summary`、`get_datetime` | 下载清单和时间信息 |
| 验证码 | `captcha_detect`、`captcha_solve` | 检测验证码并在允许时处理 |

## 经验与长期记忆

人工经验保存在 `sops/` 目录，以站点域名匹配。仓库包含实验平台的示例经验文件。成功任务的交互轨迹可提炼为较短的操作经验，并保存到 `geoagent_memory.json`。再次访问匹配站点时，系统只注入相关经验；同一站点的重复页面观测不会反复注入完整内容。

尽管代码目录仍使用 `sops` 命名，项目文档统一称其为“经验”。人工经验适合记录登录、检索入口和特殊交互约束；轨迹提炼经验用于保存常规任务中的可复用步骤。

长期记忆是本地文件，不是加密凭证库。使用凭证功能时应限制文件访问权限，并优先使用权限较小的测试账号。可从 `geoagent_memory.example.json` 创建空记忆文件。

## 实验开关

论文中的消融设置可通过以下属性控制：

```python
agent.som_enabled = False       # 不向模型提供空间感知字段
agent.memory_enabled = False    # 关闭长期记忆工具
agent.sop_enabled = False       # 不注入人工或提炼经验
```

这些开关用于实验对照，不建议在普通任务中随意更改。

## 验证与执行边界

内置文件验证默认可用，不执行任意宿主机命令。自定义脚本验证默认关闭，可在界面的“模块设置”中启用。启用后需要 Docker 或 Podman，`exec` 仅在临时容器中运行，不回退到宿主机 Shell。容器默认断网，并限制挂载目录、用户权限、CPU、内存、进程数和执行时间。配置方法见 [`sandbox/README.md`](sandbox/README.md)。

## 负责任使用

- 仅访问用户有权使用的数据和账号，并遵守目标平台的服务条款、下载限制和数据许可。
- 不应将本项目用于高频抓取或规避平台访问控制。批量任务优先使用官方 API、SDK 或平台提供的批处理方式。
- 验证码处理受 `GEOAGENT_CAPTCHA_SOLVE_ENABLED` 和 `GEOAGENT_RESPONSIBLE_USE_ACK` 控制，仅应在平台允许且用户已获授权时启用。
- 可通过 `GEOAGENT_ALLOWED_DOMAINS` 和 `GEOAGENT_BLOCKED_DOMAINS` 限制可访问域名。
- 自动化结果可能受页面改版、异步加载、网络状态和模型行为影响。重要数据应在进入分析或建模流程前进行人工复核。

## AI 辅助开发说明

项目开发过程中使用 DeepSeek-V3 提供了有限的辅助，主要包括部分辅助脚本和测试样例的初稿、错误提示与日志文本的整理，以及根据运行日志协助定位语法错误、接口适配和异常处理问题。相关内容均经过人工检查和修改。系统架构、核心方法、实验设计、结果分析及最终代码由作者完成并负责，DeepSeek-V3 未用于生成或修改实验数据。

## 许可证

MIT License
