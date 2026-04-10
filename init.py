"""
GeoNavigator — 地理科学数据智能下载助手 v7.0

★ v7.0 核心变更:
  1. 自愈SOP架构 (Self-Healing SOP): 记忆系统收敛为 "凭证+SOP" 双支柱,
     失败后自动从 UI 点击流演化出新 SOP
  2. 移除 API 探测模块 (简化架构)
  3. Text-SoM 消融更彻底: som_enabled=False 时清除所有空间语义字段 + 系统提示
  4. 修复多轮对话 bug: chat_process 异常安全, 不再阻断后续消息

模块结构:
  tool_schemas.py    - 工具Schema定义 (统一 browser 工具)
  memory.py          - 长短期记忆管理 (SOP + 凭证核心)
  browser_manager.py - Playwright浏览器管理 (OpenClaw架构)
  browser_router.py  - 浏览器Action路由器 (System1状态追踪)
  action_runner.py   - SOP 序列执行器
  task_manager.py    - 下载任务管理
  tool_executor.py   - 工具执行器
  agent.py           - Agent核心 (SOP自愈引擎)
"""

try:
    from .agent import GeoNavigator, AgentConfig, SyncGeoNavigator, SYSTEM_PROMPT
    from .tool_schemas import TOOLS_SCHEMA
    from .tool_executor import ToolExecutor
    from .memory import MemoryManager, ShortTermMemory
    from .browser_manager import BrowserManager
    from .browser_router import BrowserToolRouter
    from .task_manager import TaskManager
except ImportError:
    from agent import GeoNavigator, AgentConfig, SyncGeoNavigator, SYSTEM_PROMPT
    from tool_schemas import TOOLS_SCHEMA
    from tool_executor import ToolExecutor
    from memory import MemoryManager, ShortTermMemory
    from browser_manager import BrowserManager
    from browser_router import BrowserToolRouter
    from task_manager import TaskManager

__all__ = [
    "GeoNavigator", "AgentConfig", "SyncGeoNavigator", "SYSTEM_PROMPT",
    "TOOLS_SCHEMA", "ToolExecutor",
    "MemoryManager", "ShortTermMemory",
    "BrowserManager", "BrowserToolRouter", "TaskManager",
]