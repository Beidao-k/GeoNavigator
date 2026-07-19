AUTO_SCREENSHOT_ACTIONS = frozenset({
    "navigate", "act", "click_download", "scroll",
})

TOOLS_SCHEMA = [
    # ==================== ★★★ 统一浏览器工具 ★★★ ====================
    {
        "type": "function",
        "function": {
            "name": "browser",
            "description": (
                "【统一浏览器控制工具】所有浏览器操作通过此工具执行。\n"
                "核心工作流: navigate → snapshot → act → snapshot → act ...\n\n"
                "★★★ 空间感知DOM 纯文本快照 ★★★\n"
                "当你调用 snapshot 时，系统会执行:\n"
                "  1) DOM 扫描: 获取所有可交互元素的坐标、属性、ARIA 状态\n"
                "  2) 空间感知DOM 增强: 为每个元素附加 position/context/has_bg/visibility 等空间语义字段\n\n"
                "★★★ v7.1 弹窗感知 + 聚焦扫描 ★★★\n"
                "  - 弹窗/浮层内元素拥有专属配额 (50个), 不会被页面主体挤掉\n"
                "  - 如果点击后弹出面板但 snapshot 看不到面板内容, 可使用 focus_selector 参数:\n"
                "    snapshot(focus_selector='[role=\"dialog\"]') — 只扫描弹窗内元素\n"
                "    snapshot(focus_selector='.panel-body') — 只扫描指定面板内元素\n\n"
                "返回结果包含:\n"
                "  - elements: 结构化元素数据 (ref, role, name, href, position, context, 状态等)\n"
                "  - layout_summary: 页面整体布局概览\n"
                "通过文本数据精确定位目标元素，调用 act(ref=编号) 即可操作！\n\n"
                "可用 action:\n"
                "  navigate — 打开 URL\n"
                "  snapshot — ★ 空间感知DOM 快照 (DOM扫描 + 空间语义字段, 支持 focus_selector 聚焦)\n"
                "  act — 对元素执行操作 (click/fill/type/press/select/check/hover/drag)\n"
                "  screenshot — 纯净截图(调试用)\n"
                "  get_content — 获取页面文本/HTML\n"
                "  scroll — 滚动页面\n"
                "  wait — 等待条件满足\n"
                "  click_download — 点击并捕获原生下载\n"
                "  evaluate — 执行 JavaScript\n"
                "  tabs — 列出所有标签页\n"
                "  focus_tab — 切换标签页\n"
                "  close_tab — 关闭标签页\n"
                "  back/forward/reload — 导航\n"
                "  upload — 上传文件\n"
                "  pdf — 导出 PDF\n"
                "  dialog — 预设对话框处理\n"
                "  close — 关闭浏览器\n"
                "  slide_captcha — ★ 自动处理滑块拼图验证码（识别缺口位置+精确拖拽拼图块对齐）\n"
                "    ⚠️ 遇到拼图滑块时正确用法: 先 snapshot 拿到验证码区域的 ref，再传给 slider_ref 参数\n"
                "    例: browser(action='slide_captcha', slider_ref='e1')\n\n"
                "★★★ 关键规则:\n"
                "1. ref (如 e1, e2) 在每次 navigate/act/scroll 后自动失效，必须重新 snapshot\n"
                "2. 禁止使用 CSS 选择器点击！只能用 ref\n"
                "3. 通过 elements 中的 name/role/href/position/context 等文本字段定位元素\n"
                "4. ⚠️ 搜索框填写后必须 press Enter！严禁点击搜索框旁的图标/按钮（可能是外部链接）\n"
                "5. 点击按钮后如果 URL 没变，可能弹出了面板 — 先普通 snapshot 查看；\n"
                "   如果面板内容不完整(元素太少)，用 focus_selector 指定面板容器重新扫描"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "要执行的浏览器操作",
                        "enum": [
                            "navigate", "snapshot", "act", "screenshot",
                            "get_content", "scroll", "wait", "click_download",
                            "evaluate", "tabs", "focus_tab", "close_tab",
                            "back", "forward", "reload", "upload", "pdf",
                            "dialog", "close", "slide_captcha"
                        ]
                    },
                    "url": {
                        "type": "string",
                        "description": "URL (用于 navigate)"
                    },
                    "wait_until": {
                        "type": "string",
                        "description": "等待条件: load/domcontentloaded/networkidle",
                        "enum": ["load", "domcontentloaded", "networkidle"]
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "是否在新标签页打开 (用于 navigate)"
                    },
                    "ref": {
                        "type": "string",
                        "description": "元素引用编号 (如 e1, e2)，由 snapshot 返回的 elements 列表获得"
                    },
                    "action_type": {
                        "type": "string",
                        "description": "交互类型 (用于 act)",
                        "enum": [
                            "click", "dblclick", "fill", "type", "press",
                            "hover", "check", "uncheck", "select",
                            "scroll_into_view", "drag", "focus"
                        ]
                    },
                    "text": {
                        "type": "string",
                        "description": "输入文本 (用于 fill/type) 或按键 (用于 press)"
                    },
                    "key": {
                        "type": "string",
                        "description": "按键名称 (用于 press)，如 Enter, Tab, Escape"
                    },
                    "option": {
                        "type": "string",
                        "description": "下拉选项值 (用于 select)"
                    },
                    "to_ref": {
                        "type": "string",
                        "description": "拖拽目标 ref (用于 drag)"
                    },
                    "direction": {
                        "type": "string",
                        "description": "滚动方向",
                        "enum": ["down", "up", "top", "bottom"]
                    },
                    "pixels": {
                        "type": "integer",
                        "description": "滚动像素数"
                    },
                    "selector": {
                        "type": "string",
                        "description": "CSS 选择器 (仅用于 wait/get_content/evaluate)"
                    },
                    "focus_selector": {
                        "type": "string",
                        "description": (
                            "★ v7.1 聚焦扫描 (仅用于 snapshot)。"
                            "传入 CSS 选择器，snapshot 将只扫描该容器内的元素。"
                            "用途: 点击按钮弹出面板后, 如果普通 snapshot 看不到面板内的文件链接, "
                            "可传入面板容器选择器聚焦扫描。"
                            "常见值: '[role=\"dialog\"]', '[aria-modal=\"true\"]', "
                            "'.modal', '.popup', '.panel', '.dropdown-menu'"
                        )
                    },
                    "wait_text": {
                        "type": "string",
                        "description": "等待页面出现的文本 (用于 wait)"
                    },
                    "url_pattern": {
                        "type": "string",
                        "description": "等待 URL 匹配的 glob 模式 (用于 wait)"
                    },
                    "load_state": {
                        "type": "string",
                        "description": "等待页面加载状态 (用于 wait)",
                        "enum": ["networkidle", "domcontentloaded", "load"]
                    },
                    "js_fn": {
                        "type": "string",
                        "description": "等待 JS 表达式返回 true (用于 wait)"
                    },
                    "filename": {
                        "type": "string",
                        "description": "文件名"
                    },
                    "full_page": {
                        "type": "boolean",
                        "description": "是否全页截图"
                    },
                    "expression": {
                        "type": "string",
                        "description": "JavaScript 表达式 (用于 evaluate)"
                    },
                    "tab_id": {
                        "type": "string",
                        "description": "标签页 ID"
                    },
                    "content_type": {
                        "type": "string",
                        "description": "返回类型: text 或 html",
                        "enum": ["text", "html"]
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要上传的文件路径列表 (用于 upload)"
                    },
                    "dialog_action": {
                        "type": "string",
                        "description": "对话框操作: accept/dismiss",
                        "enum": ["accept", "dismiss"]
                    },
                    "dialog_text": {
                        "type": "string",
                        "description": "对话框输入文本"
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "超时时间（毫秒）"
                    },
                    "slider_ref": {
                        "type": "string",
                        "description": (
                            "★ 优先使用！snapshot 返回的验证码区域 ref（如 'e1'）。"
                            "系统会自动在该区域内定位背景图、拼图块和拖拽按钮，"
                            "识别缺口位置后精确拖拽拼图块使其重合。"
                        )
                    },
                    "slider_selector": {
                        "type": "string",
                        "description": (
                            "滑块按钮的 CSS 选择器（用于 slide_captcha）。"
                            "留空则系统自动探测。"
                            "常见值: '.slider-move-btn', '.tc-slider-normal', '.yidun_slider'"
                        )
                    },
                    "bg_selector": {
                        "type": "string",
                        "description": "拼图背景图(含缺口) canvas/img 的 CSS 选择器（用于 slide_captcha，可选，系统可自动检测）"
                    },
                    "piece_selector": {
                        "type": "string",
                        "description": "拼图块 canvas/img 的 CSS 选择器（用于 slide_captcha，可选，系统可自动检测）"
                    },
                    "drag_distance": {
                        "type": "integer",
                        "description": (
                            "手动指定拖拽像素数（用于 slide_captcha）。"
                            "不传则系统通过视觉识别(ddddocr/OpenCV)自动计算缺口位置。"
                            "当自动计算失败时使用，通常为 100-250px。"
                        )
                    },
                    "max_retries": {
                        "type": "integer",
                        "description": "最大重试次数（用于 slide_captcha，默认 3）"
                    },
                },
                "required": ["action"]
            }
        }
    },
    # ==================== 基础工具 ====================
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "搜索网络获取信息。返回搜索结果列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "max_results": {"type": "integer", "description": "最大返回结果数，默认5"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "获取指定URL的网页内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要获取的URL地址"},
                    "extract_links": {"type": "boolean", "description": "是否提取链接"}
                },
                "required": ["url"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "download",
            "description": "通过 HTTP 下载文件到本地任务文件夹。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "文件下载URL"},
                    "filename": {"type": "string", "description": "保存的文件名（可选）"}
                },
                "required": ["url"]
            }
        }
    },
    # ==================== FTP工具 ====================
    {
        "type": "function",
        "function": {
            "name": "ftp_download",
            "description": "FTP 下载单个文件（后台模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "FTP服务器地址"},
                    "remote_path": {"type": "string", "description": "远程文件路径"},
                    "username": {"type": "string", "description": "用户名，默认 anonymous"},
                    "password": {"type": "string", "description": "密码"},
                    "filename": {"type": "string", "description": "保存的本地文件名"},
                    "port": {"type": "integer", "description": "端口，默认21"}
                },
                "required": ["host", "remote_path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "ftp_download_dir",
            "description": "递归下载 FTP 目录（后台模式）。下载启动后请直接总结。",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "FTP服务器地址"},
                    "remote_path": {"type": "string", "description": "远程目录路径"},
                    "username": {"type": "string", "description": "用户名"},
                    "password": {"type": "string", "description": "密码"},
                    "port": {"type": "integer", "description": "端口"},
                    "file_pattern": {"type": "string", "description": "文件名过滤正则"}
                },
                "required": ["host", "remote_path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "ftp_list",
            "description": "列出FTP目录内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "FTP服务器地址"},
                    "remote_path": {"type": "string", "description": "远程目录路径"},
                    "username": {"type": "string", "description": "用户名"},
                    "password": {"type": "string", "description": "密码"},
                    "port": {"type": "integer", "description": "端口"}
                },
                "required": ["host"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "exec",
            "description": "Optionally run a Python validation command in an ephemeral container when Container Script Validation is enabled in Module Settings. Host shell execution is never used. The container mounts only the current task directory, has no network access, and enforces resource limits. Only python/python3 commands without shell operators are accepted. When disabled, use validate_data_file instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的 Shell 命令（例如 'python script.py' 或 'ls -la'）。"
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "命令执行超时时间（秒），默认60。"
                    }
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "encoding": {"type": "string"},
                    "binary": {"type": "boolean"},
                    "max_bytes": {"type": "integer"}
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "向本地工作区写入文件或追加内容。强烈建议在下载地球科学数据（如 .hdf, .nc, .csv）后，使用此工具编写定制化的 Python 脚本（可导入 h5py 等已安装库）来解析、读取元数据并验证文件完整性。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径，支持相对路径（基于当前任务工作区）或绝对路径。"
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的文件内容（如 Python 脚本源码）。"
                    },
                    "append": {
                        "type": "boolean",
                        "description": "是否以追加模式写入，默认为 false（覆盖）。"
                    }
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出目录内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "recursive": {"type": "boolean"},
                    "pattern": {"type": "string"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "validate_data_file",
            "description": "Identify and lightly validate common Earth/ESS data files after download. Detects by file signature first, then uses available readers for HDF4, HDF5, NetCDF, GeoTIFF/TIFF, ZIP/Shapefile bundles, JSON/GeoJSON, GRIB, GeoPackage, and delimited text. Use this before writing custom validation scripts, especially for .hdf files because NASA .hdf may be HDF4 rather than HDF5.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Downloaded file path, relative to current task workspace or an allowed absolute workspace path."},
                    "max_items": {"type": "integer", "description": "Maximum metadata items/datasets/variables to return; default 20."}
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "geo_catalog",
            "description": "查询内置地理数据目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["elevation", "vector", "satellite",
                                 "climate", "ocean", "all"]
                    },
                    "keyword": {"type": "string"}
                },
                "required": []
            }
        }
    },
    # ==================== 记忆系统 ====================
    {
        "type": "function",
        "function": {
            "name": "memory_store",
            "description": "存储长期记忆。用户提供账号密码时务必立即保存！",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "键名"},
                    "value": {"type": "string", "description": "内容（明文）"},
                    "category": {
                        "type": "string",
                        "enum": ["credential", "sop", "preference", "data_source",
                                 "note", "other"]
                    },
                    "description": {"type": "string"}
                },
                "required": ["key", "value"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "memory_recall",
            "description": "回忆长期记忆。访问需登录网站前务必先查凭证！",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": ["credential", "sop", "preference", "data_source",
                                 "note", "other", "all"]
                    },
                    "keyword": {"type": "string"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "memory_delete",
            "description": "删除记忆。",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"]
            }
        }
    },
    # ==================== 任务管理 ====================
    {
        "type": "function",
        "function": {
            "name": "task_summary",
            "description": "生成任务总结报告。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_description": {"type": "string"},
                    "usage_tips": {"type": "string"}
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_datetime",
            "description": "获取当前日期时间。",
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    # ==================== 验证码处理 ====================
    {
        "type": "function",
        "function": {
            "name": "captcha_detect",
            "description": (
                "检测当前页面上的验证码元素。返回验证码图片的 ref 和输入框的 ref。\n"
                "在登录页面看到验证码时使用此工具。\n"
                "★ 注意: 需要先对页面执行 browser(action='snapshot') 才能检测到验证码元素。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "captcha_solve",
            "description": "自动识别并填写图片验证码，或处理滑块验证码。默认启用；captcha_detect 发现验证码后应直接调用本工具，不要先要求用户手动输入。用户可通过 GEOAGENT_CAPTCHA_SOLVE_ENABLED=false 显式关闭。",
            "parameters": {
                "type": "object",
                "properties": {
                    "captcha_type": {
                        "type": "string",
                        "description": "验证码类型",
                        "enum": ["image", "slider"]
                    },
                    "image_ref": {
                        "type": "string",
                        "description": "验证码图片元素的 ref (如 e15)"
                    },
                    "input_ref": {
                        "type": "string",
                        "description": "验证码输入框的 ref (如 e16)"
                    },
                    "submit_ref": {
                        "type": "string",
                        "description": "提交按钮的 ref (可选)"
                    },
                    "max_retries": {
                        "type": "integer",
                        "description": "最大重试次数，默认3"
                    }
                },
                "required": ["captcha_type"]
            }
        }
    },
]