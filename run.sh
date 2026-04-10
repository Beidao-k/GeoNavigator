#!/bin/bash
# GeoNavigator V1.0 启动脚本

set -e
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

if ! command -v python3 &> /dev/null; then
    echo "❌ Python3 未安装"; exit 1
fi

# 检查核心依赖
echo "🔍 检查依赖..."
MISSING=""
python3 -c "import openai" 2>/dev/null || MISSING="$MISSING openai"
python3 -c "import aiohttp" 2>/dev/null || MISSING="$MISSING aiohttp"
python3 -c "import aiofiles" 2>/dev/null || MISSING="$MISSING aiofiles"
python3 -c "import bs4" 2>/dev/null || MISSING="$MISSING beautifulsoup4"
if [ -n "$MISSING" ]; then
    echo "📦 安装:$MISSING"
    pip install $MISSING
fi

# Web UI 模式
python3 -c "import gradio" 2>/dev/null || { echo "📦 安装 Gradio..."; pip install gradio; }

if ! python3 -c "import playwright" 2>/dev/null; then
    echo "⚠️  Playwright未安装，正在安装..."
    pip install playwright
    playwright install chromium
fi

echo ""
echo "🚀 启动 GeoNavigator Web UI..."
echo "   浏览器访问: http://localhost:7861"
echo ""
python3 web_ui.py "$@"