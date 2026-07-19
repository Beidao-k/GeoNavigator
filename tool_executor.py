import os
import json
import asyncio
import aiohttp
import aiofiles
import hashlib
import ftplib
import re
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List
from urllib.parse import urlparse
from bs4 import BeautifulSoup

# ★ v5.1: tool_schemas 的 AUTO_SCREENSHOT_ACTIONS 不再需要 (自动截图已移除)
from memory import MemoryManager, ShortTermMemory
from browser_manager import BrowserManager
from browser_router import BrowserToolRouter
from task_manager import TaskManager
from sandbox_runtime import ContainerCommandRunner, SandboxConfig, SandboxRuntimeError


class SecurityBoundaryError(Exception):
    pass


class WorkspaceGuard:
    """Runtime boundary for file and shell tools.

    All local paths used by agent tools are canonicalized and checked against
    task/workspace/download roots before IO happens. The shell remains useful
    for lightweight validation, but destructive commands and obvious escape
    attempts are rejected before execution.
    """

    DESTRUCTIVE_PATTERNS = [
        r"\brm\s+-", r"\brmdir\b", r"\brd\s+", r"\bdel\b", r"\berase\b",
        r"\bformat\b", r"\bshutdown\b", r"\breboot\b", r"\btaskkill\b",
        r"\bRemove-Item\b", r"\bSet-ExecutionPolicy\b", r"\breg\s+",
        r"\bnet\s+user\b", r"\bsc\s+", r"\bmkfs\b", r"\bdd\s+if=",
    ]
    ESCAPE_PATTERNS = [
        r"\.\.[/\\]", r"~[/\\]", r"%USERPROFILE%", r"%APPDATA%",
        r"\$HOME", r"\$env:",
    ]

    def __init__(self, get_task_dir, workspace_dir: Path, download_dir: Path):
        self._get_task_dir = get_task_dir
        self.workspace_dir = Path(workspace_dir)
        self.download_dir = Path(download_dir)

    def allowed_roots(self) -> List[Path]:
        roots = [self._get_task_dir(), self.workspace_dir, self.download_dir]
        out = []
        for root in roots:
            try:
                resolved = Path(root).resolve(strict=False)
                if resolved not in out:
                    out.append(resolved)
            except Exception:
                pass
        return out

    def write_roots(self) -> List[Path]:
        roots = [self._get_task_dir(), self.workspace_dir]
        out = []
        for root in roots:
            try:
                resolved = Path(root).resolve(strict=False)
                if resolved not in out:
                    out.append(resolved)
            except Exception:
                pass
        return out

    @staticmethod
    def _is_relative_to(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def is_allowed(self, path: Path) -> bool:
        resolved = Path(path).resolve(strict=False)
        return any(self._is_relative_to(resolved, root) for root in self.allowed_roots())

    @staticmethod
    def _reject_relative_escape(path: Path) -> None:
        if any(part == ".." for part in path.parts):
            raise SecurityBoundaryError(f"Relative path escapes task workspace: {path}")

    def _check_allowed(self, path: Path) -> Path:
        resolved = Path(path).resolve(strict=False)
        if not self.is_allowed(resolved):
            roots = "; ".join(str(r) for r in self.allowed_roots())
            raise SecurityBoundaryError(f"Path escapes workspace boundary: {resolved}. Allowed roots: {roots}")
        return resolved

    def _check_write_allowed(self, path: Path) -> Path:
        resolved = Path(path).resolve(strict=False)
        if not any(self._is_relative_to(resolved, root) for root in self.write_roots()):
            roots = "; ".join(str(r) for r in self.write_roots())
            raise SecurityBoundaryError(f"Write path escapes task/workspace boundary: {resolved}. Allowed write roots: {roots}")
        return resolved

    def safe_filename(self, filename: str, fallback: str = "download") -> str:
        name = Path(str(filename or fallback).replace("\\", "/")).name
        name = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", name).strip(" .")
        return name or fallback

    def resolve_read(self, path: str) -> Path:
        candidate = Path(path)
        if candidate.is_absolute():
            return self._check_allowed(candidate)
        self._reject_relative_escape(candidate)
        for base in [self._get_task_dir(), self.workspace_dir, self.download_dir]:
            maybe = Path(base) / candidate
            if maybe.exists():
                return self._check_allowed(maybe)
        return self._check_allowed(Path(self._get_task_dir()) / candidate)

    def resolve_write(self, path: str) -> Path:
        candidate = Path(path)
        if not candidate.is_absolute():
            self._reject_relative_escape(candidate)
            candidate = Path(self._get_task_dir()) / candidate
        resolved = self._check_write_allowed(candidate)
        self._check_write_allowed(resolved.parent)
        return resolved

    def resolve_dir(self, path: Optional[str]) -> Path:
        if not path:
            return self._check_allowed(Path(self._get_task_dir()))
        candidate = Path(path)
        if candidate.is_absolute():
            return self._check_allowed(candidate)
        self._reject_relative_escape(candidate)
        for base in [self._get_task_dir(), self.workspace_dir, self.download_dir]:
            maybe = Path(base) / candidate
            if maybe.exists():
                return self._check_allowed(maybe)
        return self._check_allowed(Path(self._get_task_dir()) / candidate)

    def validate_command(self, command: str) -> None:
        cmd = command or ""
        for pattern in self.DESTRUCTIVE_PATTERNS:
            if re.search(pattern, cmd, flags=re.IGNORECASE):
                raise SecurityBoundaryError(f"Command rejected by workspace boundary: {pattern}")
        for pattern in self.ESCAPE_PATTERNS:
            if re.search(pattern, cmd, flags=re.IGNORECASE):
                raise SecurityBoundaryError(f"Command contains a workspace escape pattern: {pattern}")

        for m in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s\"'<>|]+|/[A-Za-z0-9_./-]+)", cmd):
            raw_path = m.group(1).strip().rstrip(",;)")
            path = Path(raw_path)
            if path.exists() or path.is_absolute():
                self._check_allowed(path)


class ResponsibleUsePolicy:
    """Responsible deployment controls for public ESS platforms.

    Network tools are rate-limited per host, CAPTCHA solving can be disabled
    explicitly, and sensitive fields are redacted from audit logs.
    """

    SENSITIVE_KEYS = {
        "password", "passwd", "token", "access_token", "refresh_token",
        "api_key", "apikey", "client_key", "secret", "authorization",
        "cookie", "credentials", "value",
    }

    def __init__(self, audit_path: Path):
        self.audit_path = Path(audit_path)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        self.min_request_interval = float(os.environ.get("GEOAGENT_MIN_REQUEST_INTERVAL", "1.5"))
        self.max_active_downloads = int(os.environ.get("GEOAGENT_MAX_ACTIVE_DOWNLOADS", "3"))
        self.allowed_domains = self._parse_domain_list(os.environ.get("GEOAGENT_ALLOWED_DOMAINS", ""))
        self.blocked_domains = self._parse_domain_list(os.environ.get("GEOAGENT_BLOCKED_DOMAINS", ""))
        self.captcha_solve_enabled = os.environ.get(
            "GEOAGENT_CAPTCHA_SOLVE_ENABLED", "true"
        ).lower() in ("1", "true", "yes")
        self.responsible_ack = os.environ.get(
            "GEOAGENT_RESPONSIBLE_USE_ACK", "true"
        ).lower() in ("1", "true", "yes", "i_accept_responsible_use")
        self._last_request_by_host: Dict[str, float] = {}

    @staticmethod
    def _parse_domain_list(raw: str) -> List[str]:
        return [d.strip().lower().lstrip(".") for d in (raw or "").split(",") if d.strip()]

    @staticmethod
    def _domain_matches(host: str, domain: str) -> bool:
        host = (host or "").lower()
        domain = (domain or "").lower().lstrip(".")
        return host == domain or host.endswith("." + domain)

    def assert_domain_allowed(self, url: str, purpose: str) -> None:
        host = urlparse(url or "").netloc.lower()
        if not host:
            return
        if any(self._domain_matches(host, d) for d in self.blocked_domains):
            self.audit("domain_blocked", {"url": url, "host": host, "purpose": purpose})
            raise PermissionError(f"Responsible-use policy blocks this domain: {host}")
        if self.allowed_domains and not any(self._domain_matches(host, d) for d in self.allowed_domains):
            self.audit("domain_not_allowed", {"url": url, "host": host, "purpose": purpose})
            raise PermissionError(f"Domain is outside GEOAGENT_ALLOWED_DOMAINS: {host}")

    def _redact(self, obj):
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if str(k).lower() in self.SENSITIVE_KEYS:
                    out[k] = "<redacted>"
                else:
                    out[k] = self._redact(v)
            return out
        if isinstance(obj, list):
            return [self._redact(v) for v in obj]
        return obj

    def audit(self, event: str, data: Dict[str, Any]) -> None:
        record = {
            "ts": datetime.now().isoformat(),
            "event": event,
            "data": self._redact(data),
        }
        try:
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    async def throttle_url(self, url: str, purpose: str) -> None:
        host = urlparse(url or "").netloc.lower()
        if not host:
            return
        self.assert_domain_allowed(url, purpose)
        now = time.monotonic()
        last = self._last_request_by_host.get(host, 0.0)
        wait = self.min_request_interval - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request_by_host[host] = time.monotonic()
        self.audit("network_request", {"url": url, "host": host, "purpose": purpose})

    def assert_download_capacity(self, active_count: int, url: str) -> None:
        if active_count >= self.max_active_downloads:
            self.audit("download_blocked_capacity", {"url": url, "active_count": active_count})
            raise PermissionError(
                f"Responsible-use policy blocked download: {active_count} active downloads "
                f"(limit {self.max_active_downloads})."
            )

    def assert_captcha_allowed(self, captcha_type: str) -> None:
        if self.captcha_solve_enabled and self.responsible_ack:
            self.audit("captcha_solve_allowed", {"captcha_type": captcha_type})
            return
        self.audit("captcha_solve_blocked", {
            "captcha_type": captcha_type,
            "captcha_solve_enabled": self.captcha_solve_enabled,
            "responsible_ack": self.responsible_ack,
        })
        raise PermissionError(
            "CAPTCHA solving is disabled by responsible-use policy. "
            "Use manual verification, or explicitly set both "
            "GEOAGENT_CAPTCHA_SOLVE_ENABLED=true and "
            "GEOAGENT_RESPONSIBLE_USE_ACK=true only when this is permitted by "
            "the target platform's terms of service."
        )


class ToolExecutor:
    """工具执行器 — 所有工具的实现入口"""

    def __init__(self, download_dir: str = "./downloads",
                 workspace_dir: str = "./workspace",
                 memory_file: str = "./geonavigator_memory.json",
                 proxy_url: Optional[str] = None,
                 sandbox_config: Optional[SandboxConfig] = None):
        self.download_dir = Path(download_dir)
        self.workspace_dir = Path(workspace_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.session: Optional[aiohttp.ClientSession] = None
        self.download_history: List[Dict] = []

        self._proxy_url: Optional[str] = proxy_url

        self.browser = BrowserManager(
            download_dir=str(self.download_dir),
            proxy_url=proxy_url,
        )
        self.memory = MemoryManager(memory_file=memory_file)
        self.short_memory = ShortTermMemory()
        self.task_manager = TaskManager(base_download_dir=str(self.download_dir))
        self.guard = WorkspaceGuard(
            get_task_dir=lambda: self.task_manager.get_task_dir(),
            workspace_dir=self.workspace_dir,
            download_dir=self.download_dir,
        )
        self.command_runner = ContainerCommandRunner(sandbox_config)
        self.responsible_policy = ResponsibleUsePolicy(
            self.workspace_dir / "responsible_use_audit.jsonl"
        )

        # ★ 模块开关
        self.sop_enabled: bool = True

        self.browser_router = BrowserToolRouter(
            browser=self.browser,
            memory_manager=self.memory,
            get_task_dir=lambda: self.task_manager.get_task_dir(),
            record_file=lambda fn, url, sz, cs: self.task_manager.record_file(fn, url, sz, cs),
            short_memory=self.short_memory,
            sop_enabled_fn=lambda: self.sop_enabled,
        )

        # ★ 注册浏览器下载完成回调
        self.browser._on_download_complete_callback = lambda fn, url, sz, cs: (
            self.task_manager.record_file(fn, url, sz, cs),
            self.download_history.append({
                "url": url, "filename": fn,
                "size": sz, "timestamp": datetime.now().isoformat(),
                "method": "browser_background",
            }),
            self.short_memory.add("download", {
                "filename": fn, "url": url,
                "size_mb": round(sz / (1024*1024), 2),
                "method": "browser_background",
            }),
        )

        self._bg_tasks: Dict[str, Dict] = {}
        self.active_downloads: Dict[str, Dict] = {}
        self.geo_catalogs = self._init_geo_catalogs()

        if proxy_url:
            print(f"🌐 [ToolExecutor] 代理: {proxy_url}")

    # ==================== 代理管理 ====================

    @property
    def container_enabled(self) -> bool:
        """Whether custom validation scripts may run in a container."""
        return self.command_runner.config.mode == "container"

    def set_container_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Toggle container execution without enabling a host-shell fallback."""
        mode = "container" if enabled else "disabled"
        self.command_runner.config = replace(self.command_runner.config, mode=mode)
        return {
            "success": True,
            "enabled": bool(enabled),
            "mode": mode,
            "message": (
                "Container-based script validation is enabled."
                if enabled
                else "Container-based script validation is disabled; built-in file validation remains available."
            ),
        }

    def set_proxy(self, proxy_url: Optional[str]):
        old = self._proxy_url
        self._proxy_url = proxy_url
        if self.session and not self.session.closed:
            old_session = self.session
            self.session = None
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(old_session.close())
            except RuntimeError:
                try:
                    loop = asyncio.new_event_loop()
                    loop.run_until_complete(old_session.close())
                    loop.close()
                except Exception:
                    pass
        self.browser.set_proxy(proxy_url)
        status = f"已变更: {old} → {proxy_url}" if old != proxy_url else "未变"
        print(f"🌐 [ToolExecutor] 代理{status}")

    @property
    def _ssl_ctx(self):
        if self._proxy_url:
            return False
        return None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            timeout = aiohttp.ClientTimeout(total=3600, connect=30)
            connector = None
            if self._proxy_url:
                connector = aiohttp.TCPConnector(ssl=False)
            self.session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers={
                    "User-Agent": "GeoNavigator/1.0 (Geographic Data Download Agent; Python/aiohttp)"
                }
            )
        return self.session

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
        await self.browser.close()

    # ======================== 下载状态查询 ========================

    def get_download_status(self) -> Dict[str, Any]:
        active = []
        for dl_id, info in list(self.active_downloads.items()):
            if info.get("status") == "downloading":
                total = info.get("total", 0)
                downloaded = info.get("downloaded", 0)
                pct = min(100, round(downloaded / total * 100, 1)) if total > 0 else -1
                active.append({
                    "id": dl_id, "type": "http",
                    "filename": info.get("filename", "?"),
                    "total_mb": round(total / (1024*1024), 2) if total else 0,
                    "downloaded_mb": round(downloaded / (1024*1024), 2),
                    "percent": pct, "status": "downloading",
                })
        for task_id, info in list(self._bg_tasks.items()):
            if info.get("status") == "downloading":
                if info.get("type") == "directory":
                    total_files = info.get("total_files", 0)
                    done_files = info.get("completed_files", 0)
                    pct = round(done_files / max(1, total_files) * 100, 1)
                    active.append({
                        "id": task_id, "type": "ftp_dir",
                        "filename": f"[FTP目录] {info.get('current_file', '...')}",
                        "total_files": total_files, "completed_files": done_files,
                        "failed_files": info.get("failed_files", 0),
                        "percent": pct, "total_mb": info.get("total_size_mb", 0),
                        "status": "downloading",
                    })
                else:
                    active.append({
                        "id": task_id, "type": "ftp",
                        "filename": info.get("filename", "?"),
                        "total_mb": info.get("size_mb", 0),
                        "percent": -1, "status": "downloading",
                    })
        for dl_id, info in list(self.browser._pending_downloads.items()):
            status = info.get("status", "unknown")
            active.append({
                "id": dl_id, "type": "browser",
                "filename": info.get("filename", "?"),
                "url": info.get("url", ""),
                "path": info.get("path", ""),
                "status": status,
                "size_mb": info.get("size_mb", 0),
            })
        return {"active_count": len(active), "active": active}

    # ======================== 地理数据目录 ========================

    def _init_geo_catalogs(self) -> List[Dict]:
        return [
            {"name": "SRTM 30m Global", "category": "elevation", "description": "NASA SRTM 30米全球高程数据", "url": "https://dwtkns.com/srtm30m/", "direct_download": False, "format": "GeoTIFF", "resolution": "30m", "source": "NASA/USGS"},
            {"name": "ASTER GDEM v3", "category": "elevation", "description": "ASTER全球数字高程模型v3", "url": "https://asterweb.jpl.nasa.gov/gdem.asp", "direct_download": False, "format": "GeoTIFF", "resolution": "30m", "source": "NASA/METI"},
            {"name": "ETOPO1 Global Relief", "category": "elevation", "description": "ETOPO1全球地形起伏模型", "url": "https://www.ngdc.noaa.gov/mgg/global/relief/ETOPO1/data/bedrock/grid_registered/netcdf/ETOPO1_Bed_g_gmt4.grd.gz", "direct_download": True, "format": "NetCDF", "resolution": "1 arc-minute", "source": "NOAA", "size": "~380MB"},
            {"name": "Natural Earth 1:10m Countries", "category": "vector", "description": "1:10m国家边界矢量数据", "url": "https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_0_countries.zip", "direct_download": True, "format": "Shapefile", "source": "Natural Earth", "size": "~5MB"},
            {"name": "Natural Earth 1:10m Coastline", "category": "vector", "description": "1:10m海岸线矢量数据", "url": "https://naciscdn.org/naturalearth/10m/physical/ne_10m_coastline.zip", "direct_download": True, "format": "Shapefile", "source": "Natural Earth", "size": "~2MB"},
            {"name": "Natural Earth 1:110m Quick Start", "category": "vector", "description": "1:110m快速入门包", "url": "https://naciscdn.org/naturalearth/110m/cultural/ne_110m_admin_0_countries.zip", "direct_download": True, "format": "Shapefile", "source": "Natural Earth", "size": "~300KB"},
            {"name": "GADM Administrative Boundaries", "category": "vector", "description": "全球行政边界数据库", "url": "https://gadm.org/download_world.html", "direct_download": False, "format": "GeoPackage/Shapefile", "source": "GADM"},
            {"name": "Landsat Collection 2", "category": "satellite", "description": "Landsat系列卫星数据", "url": "https://earthexplorer.usgs.gov/", "direct_download": False, "format": "GeoTIFF", "source": "USGS"},
            {"name": "Sentinel-2 L2A", "category": "satellite", "description": "Sentinel-2 L2A大气校正产品", "url": "https://scihub.copernicus.eu/", "direct_download": False, "format": "JPEG2000/GeoTIFF", "source": "ESA/Copernicus"},
            {"name": "WorldClim 2.1", "category": "climate", "description": "全球气候数据", "url": "https://www.worldclim.org/data/worldclim21.html", "direct_download": False, "format": "GeoTIFF", "source": "WorldClim"},
            {"name": "ERA5 Reanalysis", "category": "climate", "description": "ERA5全球再分析数据", "url": "https://cds.climate.copernicus.eu/", "direct_download": False, "format": "NetCDF/GRIB", "source": "ECMWF/Copernicus"},
            {"name": "GEBCO Bathymetry", "category": "ocean", "description": "GEBCO全球海底地形数据", "url": "https://www.gebco.net/data_and_products/gridded_bathymetry_data/", "direct_download": False, "format": "NetCDF", "source": "GEBCO"},
        ]

    # ======================== 搜索工具 ========================

    async def web_search(self, query: str, max_results: int = 5) -> Dict[str, Any]:
        engines = [("bing", self._search_bing), ("baidu", self._search_baidu), ("duckduckgo", self._search_duckduckgo)]
        last_error = ""
        for engine_name, engine_func in engines:
            try:
                results = await engine_func(query, max_results)
                if results:
                    self.short_memory.add("search", {"query": query, "count": len(results), "engine": engine_name})
                    return {"success": True, "query": query, "results": results, "count": len(results), "engine": engine_name}
            except Exception as e:
                last_error = f"{engine_name}: {str(e)}"
                continue
        return {"success": False, "error": f"所有搜索引擎均失败。最后错误: {last_error}"}

    async def _search_bing(self, query: str, max_results: int = 5) -> List[Dict]:
        session = await self._get_session()
        params = {"q": query, "count": str(max_results)}
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        timeout = aiohttp.ClientTimeout(total=15, connect=10)
        await self.responsible_policy.throttle_url("https://cn.bing.com/search", "web_search")
        async with session.get("https://cn.bing.com/search", params=params, headers=headers, timeout=timeout, proxy=self._proxy_url) as response:
            if response.status != 200: raise Exception(f"HTTP {response.status}")
            html = await response.text()
            soup = BeautifulSoup(html, 'html.parser')
            results = []
            for item in soup.select('#b_results .b_algo')[:max_results]:
                title_elem = item.select_one('h2')
                link_elem = item.select_one('h2 a')
                snippet_elem = item.select_one('.b_caption p') or item.select_one('p')
                if title_elem and link_elem:
                    results.append({"title": title_elem.get_text(strip=True), "url": link_elem.get('href', ''), "snippet": snippet_elem.get_text(strip=True) if snippet_elem else ""})
            if not results:
                for item in soup.select('li.b_algo')[:max_results]:
                    h2 = item.find('h2')
                    if h2 and h2.find('a'):
                        a = h2.find('a'); p = item.find('p')
                        results.append({"title": h2.get_text(strip=True), "url": a.get('href', ''), "snippet": p.get_text(strip=True) if p else ""})
            return results

    async def _search_baidu(self, query: str, max_results: int = 5) -> List[Dict]:
        session = await self._get_session()
        params = {"wd": query, "rn": str(max_results)}
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept-Language": "zh-CN,zh;q=0.9"}
        timeout = aiohttp.ClientTimeout(total=15, connect=10)
        await self.responsible_policy.throttle_url("https://www.baidu.com/s", "web_search")
        async with session.get("https://www.baidu.com/s", params=params, headers=headers, timeout=timeout, proxy=self._proxy_url) as response:
            if response.status != 200: raise Exception(f"HTTP {response.status}")
            html = await response.text()
            soup = BeautifulSoup(html, 'html.parser')
            results = []
            for item in soup.select('.result, .c-container')[:max_results]:
                title_elem = item.select_one('h3')
                if not title_elem: continue
                link_elem = title_elem.find('a')
                snippet_elem = (item.select_one('.c-abstract') or item.select_one('.content-right_8Zs40') or item.select_one('.c-span-last') or item.find('span', class_=re.compile(r'content')))
                results.append({"title": title_elem.get_text(strip=True), "url": link_elem.get('href', '') if link_elem else "", "snippet": snippet_elem.get_text(strip=True) if snippet_elem else ""})
            return results

    async def _search_duckduckgo(self, query: str, max_results: int = 5) -> List[Dict]:
        import urllib.parse
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=10, connect=5)
        await self.responsible_policy.throttle_url("https://html.duckduckgo.com/html/", "web_search")
        async with session.post("https://html.duckduckgo.com/html/", data={"q": query}, timeout=timeout, proxy=self._proxy_url) as response:
            if response.status != 200: raise Exception(f"HTTP {response.status}")
            html = await response.text()
            soup = BeautifulSoup(html, 'html.parser')
            results = []
            for result in soup.select('.result')[:max_results]:
                title_elem = result.select_one('.result__title')
                snippet_elem = result.select_one('.result__snippet')
                if title_elem:
                    href = title_elem.find('a')
                    url = ""
                    if href and href.get('href'):
                        url = href['href']
                        if 'uddg=' in url:
                            parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                            url = parsed.get('uddg', [url])[0]
                    results.append({"title": title_elem.get_text(strip=True), "url": url, "snippet": snippet_elem.get_text(strip=True) if snippet_elem else ""})
            return results

    # ======================== 网页获取 ========================

    async def web_fetch(self, url: str, extract_links: bool = False) -> Dict[str, Any]:
        try:
            session = await self._get_session()
            await self.responsible_policy.throttle_url(url, "web_fetch")
            async with session.get(url, proxy=self._proxy_url) as response:
                if response.status != 200:
                    return {"success": False, "error": f"获取失败: HTTP {response.status}"}
                content_type = response.headers.get('Content-Type', '')
                if 'text/html' in content_type:
                    html = await response.text()
                    soup = BeautifulSoup(html, 'html.parser')
                    for script in soup(['script', 'style', 'nav', 'footer', 'header']): script.decompose()
                    text = soup.get_text(separator='\n', strip=True)
                    text = re.sub(r'\n{3,}', '\n\n', text)
                    if len(text) > 15000: text = text[:15000] + "\n\n... (内容已截断)"
                    ftp_links = self._detect_ftp_info(html, text)
                    result = {"success": True, "url": url, "content_type": content_type, "text": text}
                    if ftp_links: result["ftp_info"] = ftp_links; result["ftp_detected"] = True
                    if extract_links:
                        links = []
                        for a in soup.find_all('a', href=True)[:50]:
                            href = a['href']
                            if href.startswith('/'): parsed = urlparse(url); href = f"{parsed.scheme}://{parsed.netloc}{href}"
                            elif not href.startswith('http'): continue
                            links.append({"text": a.get_text(strip=True)[:100], "url": href})
                        result["links"] = links
                    self.short_memory.add("page_visit", {"url": url})
                    return result
                else:
                    return {"success": True, "url": url, "content_type": content_type, "size": response.headers.get('Content-Length', 'unknown'), "text": f"[非HTML内容: {content_type}]"}
        except Exception as e:
            return {"success": False, "error": f"获取出错: {str(e)}"}

    def _detect_ftp_info(self, html: str, text: str) -> List[Dict[str, str]]:
        ftp_info = []
        combined = html + "\n" + text
        for match in re.finditer(r'ftp://([^\s<>"\']+)', combined):
            ftp_url = match.group(0); parsed = urlparse(ftp_url)
            ftp_info.append({"type": "ftp_url", "url": ftp_url, "host": parsed.hostname or "", "path": parsed.path or "/", "username": parsed.username or "anonymous", "password": parsed.password or ""})
        host_patterns = [r'(?:FTP|ftp)[^:：]*[：:]\s*([a-zA-Z0-9._-]+\.[a-zA-Z]{2,})', r'(?:FTP|ftp)\s*(?:地址|服务器|server|host)[^:：]*[：:]\s*([a-zA-Z0-9._-]+\.[a-zA-Z]{2,})']
        found_hosts = [fi.get("host") for fi in ftp_info]
        for pattern in host_patterns:
            for match in re.finditer(pattern, combined, re.IGNORECASE):
                host = match.group(1).strip().rstrip('.,;:')
                if host not in found_hosts and len(host) > 4:
                    found_hosts.append(host)
                    ftp_info.append({"type": "ftp_mention", "host": host, "path": "/", "username": "anonymous", "password": ""})
        return ftp_info

    # ======================== HTTP下载 ========================

    async def download(self, url: str, filename: Optional[str] = None) -> Dict[str, Any]:
        try:
            session = await self._get_session()
            self.responsible_policy.assert_download_capacity(len(self.active_downloads), url)
            await self.responsible_policy.throttle_url(url, "download")
            save_dir = self.task_manager.get_task_dir()
            async with session.get(url, allow_redirects=True, proxy=self._proxy_url) as response:
                if response.status != 200:
                    return {"success": False, "error": f"下载失败: HTTP {response.status}"}
                if not filename:
                    cd = response.headers.get('Content-Disposition', '')
                    if 'filename=' in cd:
                        match = re.search(r'filename[*]?=["\']?([^"\';\n]+)', cd)
                        if match: filename = match.group(1).strip()
                    if not filename: filename = os.path.basename(urlparse(url).path)
                    if not filename: filename = f"download_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                filename = self.guard.safe_filename(filename)
                filepath = self.guard.resolve_write(filename)
                total_size = int(response.headers.get('Content-Length', 0))
                dl_id = f"http_{datetime.now().strftime('%H%M%S')}_{filename}"
                self.active_downloads[dl_id] = {"type": "http", "filename": filename, "url": url, "total": total_size, "downloaded": 0, "status": "downloading", "started_at": datetime.now().isoformat()}
                downloaded = 0
                async with aiofiles.open(filepath, 'wb') as f:
                    async for chunk in response.content.iter_chunked(8192):
                        await f.write(chunk); downloaded += len(chunk)
                        self.active_downloads[dl_id]["downloaded"] = downloaded
                self.active_downloads[dl_id]["status"] = "completed"
                hash_md5 = hashlib.md5()
                async with aiofiles.open(filepath, 'rb') as f:
                    while chunk := await f.read(8192): hash_md5.update(chunk)
                checksum = hash_md5.hexdigest()
                self.download_history.append({"url": url, "filename": filename, "path": str(filepath), "size": downloaded, "checksum": checksum, "timestamp": datetime.now().isoformat()})
                self.task_manager.record_file(filename, url, downloaded, checksum)
                self.short_memory.add("download", {"filename": filename, "url": url, "size_mb": round(downloaded / (1024*1024), 2)})
                self.active_downloads.pop(dl_id, None)
                return {"success": True, "url": url, "filename": filename, "path": str(filepath.absolute()), "task_dir": str(save_dir), "size": downloaded, "size_mb": round(downloaded / (1024*1024), 2), "checksum": checksum}
        except Exception as e:
            for k in list(self.active_downloads):
                if self.active_downloads[k].get("url") == url: self.active_downloads[k]["status"] = "failed"
            return {"success": False, "error": f"下载出错: {str(e)}"}

    # ======================== FTP工具 ========================

    async def ftp_download(self, host: str, remote_path: str, username: str = "anonymous", password: str = "geonavigator@example.com", filename: Optional[str] = None, port: int = 21) -> Dict[str, Any]:
        try:
            save_dir = self.task_manager.get_task_dir()
            self.responsible_policy.assert_download_capacity(len(self.active_downloads) + len(self._bg_tasks), f"ftp://{host}{remote_path}")
            self.responsible_policy.audit("ftp_download_start", {"host": host, "remote_path": remote_path, "username": username})
            if not filename:
                filename = os.path.basename(remote_path)
                if not filename: filename = f"ftp_download_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            filename = self.guard.safe_filename(filename)
            filepath = self.guard.resolve_write(filename)
            ftp_url = f"ftp://{host}{remote_path}"
            loop = asyncio.get_event_loop()
            file_size = await loop.run_in_executor(None, self._ftp_get_size, host, port, username, password, remote_path)
            size_mb = round(file_size / (1024 * 1024), 2) if file_size > 0 else 0
            import threading
            task_id = f"ftp_{datetime.now().strftime('%H%M%S')}_{filename}"
            self._bg_tasks[task_id] = {"status": "downloading", "filename": filename, "filepath": str(filepath), "url": ftp_url, "size": file_size, "size_mb": size_mb, "started_at": datetime.now().isoformat(), "completed_at": None, "error": None}
            def _bg_download():
                try:
                    ftp = ftplib.FTP(); ftp.connect(host, port, timeout=60); ftp.login(username, password); ftp.set_pasv(True)
                    with open(str(filepath), 'wb') as f: ftp.retrbinary(f'RETR {remote_path}', f.write, blocksize=8192)
                    ftp.quit()
                    actual_size = filepath.stat().st_size
                    self._bg_tasks[task_id].update({"status": "completed", "size": actual_size, "size_mb": round(actual_size/(1024*1024), 2), "completed_at": datetime.now().isoformat()})
                    self.task_manager.record_file(filename, ftp_url, actual_size, "")
                    self.download_history.append({"url": ftp_url, "filename": filename, "path": str(filepath), "size": actual_size, "timestamp": datetime.now().isoformat()})
                    print(f"✅ [FTP后台] 完成: {filename} ({round(actual_size/(1024*1024),2)} MB)")
                except Exception as e:
                    self._bg_tasks[task_id].update({"status": "failed", "error": str(e)})
                    print(f"❌ [FTP后台] 失败: {ftp_url} — {e}")
            threading.Thread(target=_bg_download, daemon=True).start()
            return {"success": True, "background": True, "task_id": task_id, "filename": filename, "path": str(filepath.absolute()), "task_dir": str(save_dir), "ftp_host": host, "remote_path": remote_path, "estimated_size_mb": size_mb, "message": f"FTP单文件下载已在后台启动: {filename}" + (f" (预估 {size_mb} MB)" if size_mb > 0 else "") + f"，保存到 {save_dir}。"}
        except Exception as e:
            return {"success": False, "error": f"FTP下载出错: {str(e)}"}

    async def ftp_download_dir(self, host: str, remote_path: str = "/", username: str = "anonymous", password: str = "geonavigator@example.com", port: int = 21, file_pattern: Optional[str] = None) -> Dict[str, Any]:
        try:
            save_dir = self.task_manager.get_task_dir()
            ftp_url = f"ftp://{host}{remote_path}"
            self.responsible_policy.assert_download_capacity(len(self.active_downloads) + len(self._bg_tasks), ftp_url)
            self.responsible_policy.audit("ftp_dir_download_start", {"host": host, "remote_path": remote_path, "username": username})
            loop = asyncio.get_event_loop()
            file_list = await loop.run_in_executor(None, self._ftp_list_recursive_sync, host, port, username, password, remote_path, file_pattern)
            if not file_list: return {"success": False, "error": f"FTP目录为空或无法访问: {remote_path}"}
            total_size = sum(f.get("size", 0) for f in file_list)
            total_size_mb = round(total_size / (1024 * 1024), 2)
            total_size_gb = round(total_size / (1024 * 1024 * 1024), 2)
            dirs = set()
            for f in file_list:
                parent = os.path.dirname(f["path"])
                if parent != remote_path.rstrip("/"): dirs.add(parent)
            import threading
            task_id = f"ftp_dir_{datetime.now().strftime('%H%M%S')}"
            self._bg_tasks[task_id] = {"status": "downloading", "type": "directory", "remote_path": remote_path, "total_files": len(file_list), "completed_files": 0, "failed_files": 0, "total_size_mb": total_size_mb, "save_dir": str(save_dir), "started_at": datetime.now().isoformat(), "completed_at": None, "error": None, "current_file": ""}
            def _bg_download_dir():
                completed, failed = 0, 0
                try:
                    ftp = ftplib.FTP(); ftp.connect(host, port, timeout=60); ftp.login(username, password); ftp.set_pasv(True)
                    for fi in file_list:
                        rpath = fi["path"]; rel = rpath[len(remote_path):] if rpath.startswith(remote_path) else rpath
                        rel_name = rel.lstrip("/\\")
                        local_path = self.guard.resolve_write(rel_name)
                        local_path.parent.mkdir(parents=True, exist_ok=True)
                        self._bg_tasks[task_id]["current_file"] = rel_name
                        try:
                            with open(str(local_path), 'wb') as f: ftp.retrbinary(f'RETR {rpath}', f.write, blocksize=8192)
                            completed += 1
                        except Exception:
                            failed += 1
                            try: ftp.quit()
                            except: pass
                            try: ftp = ftplib.FTP(); ftp.connect(host, port, timeout=60); ftp.login(username, password); ftp.set_pasv(True)
                            except: break
                        self._bg_tasks[task_id]["completed_files"] = completed
                        self._bg_tasks[task_id]["failed_files"] = failed
                    try: ftp.quit()
                    except: pass
                    actual_size = sum(f.stat().st_size for f in save_dir.rglob("*") if f.is_file())
                    self._bg_tasks[task_id].update({"status": "completed", "completed_at": datetime.now().isoformat(), "actual_size_mb": round(actual_size/(1024*1024), 2)})
                    dir_name = os.path.basename(remote_path.rstrip('/')) or "ftp_data"
                    self.task_manager.record_file(f"[FTP目录] {dir_name} ({completed}个文件)", ftp_url, actual_size, "")
                except Exception as e:
                    self._bg_tasks[task_id].update({"status": "failed", "error": str(e)})
            threading.Thread(target=_bg_download_dir, daemon=True).start()
            preview = [f["path"].split("/")[-1] for f in file_list[:5]]
            if len(file_list) > 5: preview.append(f"... 另外 {len(file_list) - 5} 个文件")
            return {"success": True, "background": True, "is_dir_download": True, "task_id": task_id, "total_files": len(file_list), "total_size_mb": total_size_mb, "total_size_gb": total_size_gb, "subdirectories": len(dirs), "save_dir": str(save_dir), "ftp_host": host, "remote_path": remote_path, "file_pattern": file_pattern, "preview_files": preview, "message": f"FTP目录下载已在后台启动！共 {len(file_list)} 个文件, {len(dirs)} 个子目录, 预估 {total_size_gb} GB"}
        except Exception as e:
            return {"success": False, "error": f"FTP目录下载出错: {str(e)}"}

    def _ftp_list_recursive_sync(self, host, port, username, password, remote_path, file_pattern=None):
        all_files = []; pattern_re = re.compile(file_pattern) if file_pattern else None
        try:
            ftp = ftplib.FTP(); ftp.connect(host, port, timeout=30); ftp.login(username, password); ftp.set_pasv(True)
            def _recurse(dir_path):
                try:
                    ftp.cwd(dir_path); lines = []; ftp.retrlines('LIST', lines.append)
                    for line in lines:
                        parts = line.split(None, 8)
                        if len(parts) < 9: continue
                        name = parts[8].strip()
                        if name in ('.', '..'): continue
                        full = dir_path.rstrip('/') + '/' + name
                        if line.startswith('d'): _recurse(full)
                        else:
                            try: size = int(parts[4])
                            except: size = 0
                            if pattern_re and not pattern_re.search(name): continue
                            all_files.append({"path": full, "name": name, "size": size})
                except Exception as e: print(f"  ⚠️ 无法进入 {dir_path}: {e}")
            _recurse(remote_path.rstrip('/') or '/'); ftp.quit()
        except Exception as e: print(f"❌ FTP扫描失败: {e}")
        return all_files

    def _ftp_get_size(self, host, port, username, password, remote_path):
        try:
            ftp = ftplib.FTP(); ftp.connect(host, port, timeout=15); ftp.login(username, password); ftp.set_pasv(True)
            size = ftp.size(remote_path); ftp.quit(); return size if size else 0
        except: return 0

    async def ftp_list(self, host: str, remote_path: str = "/", username: str = "anonymous", password: str = "geonavigator@example.com", port: int = 21) -> Dict[str, Any]:
        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, self._ftp_list_sync, host, port, username, password, remote_path)
        except Exception as e:
            return {"success": False, "error": f"FTP列表出错: {str(e)}"}

    def _ftp_list_sync(self, host, port, username, password, remote_path):
        try:
            ftp = ftplib.FTP(); ftp.connect(host, port, timeout=30); ftp.login(username, password); ftp.set_pasv(True); ftp.cwd(remote_path)
            lines = []; ftp.retrlines('LIST', lines.append); items = []
            for line in lines:
                parts = line.split(None, 8)
                if len(parts) >= 9:
                    name = parts[8]; is_dir = line.startswith('d')
                    items.append({"name": name, "type": "dir" if is_dir else "file", "size": parts[4] if not is_dir else "", "raw": line})
                elif len(parts) >= 1: items.append({"name": parts[-1], "type": "unknown", "raw": line})
            ftp.quit()
            return {"success": True, "host": host, "path": remote_path, "count": len(items), "items": items}
        except ftplib.all_errors as e: return {"success": False, "error": f"FTP错误: {str(e)}"}

    # ======================== 系统工具 ========================

    async def exec(self, command: str, timeout: int = 60) -> Dict[str, Any]:
        if not self.container_enabled:
            return {
                "success": False,
                "disabled": True,
                "container_enabled": False,
                "error": (
                    "Container script validation is disabled. Use validate_data_file for "
                    "built-in validation, or enable it in Module Settings to run a custom script."
                ),
            }
        try:
            self.guard.validate_command(command)
            task_dir = self.guard.resolve_dir(None)
            result = await self.command_runner.run(command, task_dir, timeout)
            self.responsible_policy.audit("sandbox_exec", {
                "success": result.get("success", False),
                "runtime": result.get("runtime", ""),
                "image": result.get("image", ""),
                "returncode": result.get("returncode"),
                "workspace": str(task_dir),
            })
            return result
        except (SecurityBoundaryError, SandboxRuntimeError) as e:
            self.responsible_policy.audit("sandbox_exec_rejected", {
                "reason": str(e),
            })
            return {"success": False, "error": f"Security boundary violation: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Sandbox execution error: {str(e)}"}

    async def read_file(self, path: str, encoding: str = 'utf-8', binary: bool = False,
                        max_bytes: int = 10000) -> Dict[str, Any]:
        try:
            filepath = self.guard.resolve_read(path)
            if not filepath.exists():
                return {"success": False, "error": f"File does not exist: {path}"}
            stat = filepath.stat()
            if binary:
                async with aiofiles.open(filepath, 'rb') as f:
                    content = await f.read(max_bytes)
                return {
                    "success": True,
                    "path": str(filepath),
                    "size": stat.st_size,
                    "binary": True,
                    "hex_preview": content[:200].hex(),
                    "first_bytes": list(content[:50]),
                }
            async with aiofiles.open(filepath, 'r', encoding=encoding) as f:
                content = await f.read(max_bytes)
            return {
                "success": True,
                "path": str(filepath),
                "size": stat.st_size,
                "content": content,
                "truncated": stat.st_size > max_bytes,
            }
        except SecurityBoundaryError as e:
            return {"success": False, "error": f"Security boundary violation: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Read error: {str(e)}"}

    async def write_file(self, path: str, content: str, append: bool = False) -> Dict[str, Any]:
        try:
            filepath = self.guard.resolve_write(path)
            filepath.parent.mkdir(parents=True, exist_ok=True)
            mode = 'a' if append else 'w'
            async with aiofiles.open(filepath, mode, encoding='utf-8') as f:
                await f.write(content)
            return {
                "success": True,
                "path": str(filepath),
                "size": len(content),
                "mode": "append" if append else "write",
            }
        except SecurityBoundaryError as e:
            return {"success": False, "error": f"Security boundary violation: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Write error: {str(e)}"}

    async def list_dir(self, path: Optional[str] = None, recursive: bool = False,
                       pattern: Optional[str] = None) -> Dict[str, Any]:
        try:
            dirpath = self.guard.resolve_dir(path)
            if not dirpath.exists():
                return {"success": False, "error": f"Directory does not exist: {path}"}
            if not dirpath.is_dir():
                return {"success": False, "error": f"Not a directory: {path}"}
            glob_pattern = pattern or '*'
            items = list(dirpath.rglob(glob_pattern) if recursive else dirpath.glob(glob_pattern))
            files = []
            for item in items[:100]:
                try:
                    item_path = self.guard._check_allowed(item)
                    stat = item_path.stat()
                    files.append({
                        "name": item_path.name,
                        "path": str(item_path),
                        "type": "dir" if item_path.is_dir() else "file",
                        "size": stat.st_size if item_path.is_file() else 0,
                        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    })
                except Exception:
                    pass
            files.sort(key=lambda x: (x['type'] == 'file', x['name']))
            return {"success": True, "path": str(dirpath), "count": len(files), "files": files}
        except SecurityBoundaryError as e:
            return {"success": False, "error": f"Security boundary violation: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"List error: {str(e)}"}


    async def validate_data_file(self, path: str, max_items: int = 20) -> Dict[str, Any]:
        """Identify and lightly validate common ESS data files.

        This tool starts with file signatures instead of extensions. Many NASA
        .hdf products are HDF4 and will fail with h5py even when healthy.
        """
        try:
            filepath = self.guard.resolve_read(path)
            if not filepath.exists():
                return {"success": False, "error": f"File does not exist: {path}"}
            if not filepath.is_file():
                return {"success": False, "error": f"Not a file: {path}"}

            stat = filepath.stat()
            with open(filepath, "rb") as f:
                header = f.read(512)

            detected = self._detect_data_format(filepath, header)
            result: Dict[str, Any] = {
                "success": True,
                "path": str(filepath),
                "filename": filepath.name,
                "size": stat.st_size,
                "size_mb": round(stat.st_size / (1024 * 1024), 3),
                "format": detected,
                "header_hex": header[:16].hex(),
                "validation_level": "signature",
                "readable": False,
                "warnings": [],
                "metadata": {},
            }

            result.update(self._read_data_metadata(filepath, detected, max_items=max_items))
            return result
        except SecurityBoundaryError as e:
            return {"success": False, "error": f"Security boundary violation: {str(e)}"}
        except Exception as e:
            return {"success": False, "error": f"Validation error: {str(e)}"}

    @staticmethod
    def _detect_data_format(filepath: Path, header: bytes) -> str:
        lower_name = filepath.name.lower()
        if header.startswith(b"\x89HDF\r\n\x1a\n"):
            return "HDF5"
        if header[:4] == bytes.fromhex("0e031301"):
            return "HDF4"
        if header.startswith(b"CDF\x01") or header.startswith(b"CDF\x02") or header.startswith(b"CDF\x05"):
            return "NetCDF classic"
        if header.startswith(b"PK\x03\x04") or header.startswith(b"PK\x05\x06") or header.startswith(b"PK\x07\x08"):
            return "ZIP"
        if header[:4] in (b"II*\x00", b"MM\x00*") or lower_name.endswith((".tif", ".tiff", ".geotiff")):
            return "GeoTIFF/TIFF"
        stripped = header.lstrip()
        if stripped.startswith(b"{") or stripped.startswith(b"["):
            return "JSON/GeoJSON"
        if header.startswith(b"GRIB"):
            return "GRIB"
        if header.startswith(b"SQLite format 3") and lower_name.endswith(".gpkg"):
            return "GeoPackage"
        if header.startswith(b"SQLite format 3"):
            return "SQLite"
        if lower_name.endswith((".shp", ".shx", ".dbf")):
            return "ESRI Shapefile component"
        if lower_name.endswith((".csv", ".tsv", ".txt")):
            return "Delimited text"
        return "Unknown"

    @staticmethod
    def _read_data_metadata(filepath: Path, detected: str, max_items: int = 20) -> Dict[str, Any]:
        max_items = max(1, min(int(max_items or 20), 100))
        try:
            if detected == "HDF5":
                import h5py
                datasets = []
                with h5py.File(filepath, "r") as ds:
                    attrs = {str(k): str(v)[:300] for k, v in list(ds.attrs.items())[:max_items]}
                    def visitor(name, obj):
                        if len(datasets) >= max_items:
                            return
                        if hasattr(obj, "shape"):
                            datasets.append({
                                "name": name,
                                "shape": tuple(int(x) for x in obj.shape),
                                "dtype": str(obj.dtype),
                            })
                    ds.visititems(visitor)
                return {
                    "validation_level": "library_open",
                    "readable": True,
                    "metadata": {"global_attrs": attrs, "datasets": datasets},
                }

            if detected == "NetCDF classic":
                import netCDF4
                with netCDF4.Dataset(filepath, "r") as ds:
                    dims = {k: len(v) for k, v in list(ds.dimensions.items())[:max_items]}
                    vars_ = {
                        k: {"shape": tuple(int(x) for x in v.shape), "dtype": str(v.dtype)}
                        for k, v in list(ds.variables.items())[:max_items]
                    }
                    attrs = {k: str(getattr(ds, k))[:300] for k in ds.ncattrs()[:max_items]}
                return {
                    "validation_level": "library_open",
                    "readable": True,
                    "metadata": {"dimensions": dims, "variables": vars_, "global_attrs": attrs},
                }

            if detected == "HDF4":
                try:
                    from pyhdf.SD import SD, SDC
                except Exception as e:
                    return {
                        "validation_level": "signature",
                        "readable": False,
                        "warnings": [
                            "HDF4 signature is valid, but pyhdf is unavailable in this runtime.",
                            f"pyhdf import error: {e}",
                        ],
                        "metadata": {},
                    }
                hdf = SD(str(filepath), SDC.READ)
                try:
                    datasets = []
                    for name, info in list(hdf.datasets().items())[:max_items]:
                        datasets.append({"name": name, "shape": info[0], "dtype_code": info[1], "dims": info[2]})
                    attrs = {str(k): str(v)[:300] for k, v in list(hdf.attributes().items())[:max_items]}
                finally:
                    hdf.end()
                return {
                    "validation_level": "library_open",
                    "readable": True,
                    "metadata": {"global_attrs": attrs, "datasets": datasets},
                }

            if detected == "ZIP":
                with zipfile.ZipFile(filepath, "r") as zf:
                    all_names = zf.namelist()
                    names = all_names[:max_items]
                    lower_names = {n.lower() for n in all_names}
                    bad_file = zf.testzip()
                warnings = []
                if bad_file:
                    warnings.append(f"ZIP integrity check failed at member: {bad_file}")
                return {
                    "validation_level": "library_open" if not bad_file else "container_error",
                    "readable": bad_file is None,
                    "warnings": warnings,
                    "metadata": {
                        "members": names,
                        "is_shapefile_bundle": bool(
                            any(n.endswith(".shp") for n in lower_names)
                            and any(n.endswith(".dbf") for n in lower_names)
                            and any(n.endswith(".shx") for n in lower_names)
                        ),
                    },
                }

            if detected == "GeoPackage":
                try:
                    import sqlite3
                    with sqlite3.connect(f"file:{filepath}?mode=ro", uri=True) as conn:
                        cur = conn.execute("select table_name, data_type, identifier, srs_id from gpkg_contents limit ?", (max_items,))
                        layers = [
                            {"table_name": r[0], "data_type": r[1], "identifier": r[2], "srs_id": r[3]}
                            for r in cur.fetchall()
                        ]
                        cur = conn.execute("select organization, organization_coordsys_id, definition from gpkg_spatial_ref_sys limit ?", (max_items,))
                        srs = [
                            {"organization": r[0], "code": r[1], "definition": str(r[2])[:200]}
                            for r in cur.fetchall()
                        ]
                    return {
                        "validation_level": "library_open",
                        "readable": True,
                        "metadata": {"layers": layers, "spatial_ref_sys": srs},
                    }
                except Exception as e:
                    return {
                        "validation_level": "signature",
                        "readable": False,
                        "warnings": [f"GeoPackage SQLite signature is valid, but metadata query failed: {e}"],
                        "metadata": {},
                    }

            if detected == "GeoTIFF/TIFF":
                try:
                    import rasterio
                except Exception as e:
                    return {
                        "validation_level": "signature",
                        "readable": False,
                        "warnings": [f"TIFF signature is valid, but rasterio is unavailable: {e}"],
                        "metadata": {},
                    }
                with rasterio.open(filepath) as ds:
                    return {
                        "validation_level": "library_open",
                        "readable": True,
                        "metadata": {
                            "driver": ds.driver,
                            "width": ds.width,
                            "height": ds.height,
                            "count": ds.count,
                            "crs": str(ds.crs) if ds.crs else "",
                            "bounds": tuple(float(x) for x in ds.bounds),
                            "dtypes": list(ds.dtypes),
                        },
                    }

            if detected == "JSON/GeoJSON":
                with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                    data = json.load(f)
                metadata = {"json_type": type(data).__name__}
                if isinstance(data, dict):
                    metadata["keys"] = list(data.keys())[:max_items]
                    if data.get("type"):
                        metadata["geojson_type"] = data.get("type")
                    if isinstance(data.get("features"), list):
                        metadata["feature_count"] = len(data["features"])
                return {"validation_level": "library_open", "readable": True, "metadata": metadata}

            return {
                "validation_level": "signature",
                "readable": detected != "Unknown",
                "warnings": [] if detected != "Unknown" else ["Unknown file signature; use a format-specific reader if needed."],
                "metadata": {},
            }
        except Exception as e:
            return {
                "validation_level": "open_failed",
                "readable": False,
                "warnings": [f"{detected} reader failed: {e}"],
                "metadata": {},
            }

    async def geo_catalog(self, category: str = "all", keyword: Optional[str] = None) -> Dict[str, Any]:
        results = [item for item in self.geo_catalogs if (category == "all" or item["category"] == category) and (not keyword or keyword.lower() in item["name"].lower() or keyword.lower() in item["description"].lower())]
        return {"success": True, "category": category, "keyword": keyword, "count": len(results), "catalogs": results}

    # ======================== 记忆工具 (v4.4 修复) ========================

    async def memory_store(self, key: str, value: str, category: str = "other",
                           description: str = "") -> Dict[str, Any]:
        """★ v4.4 修复:
          1. credential 类型绝不提纯 — 密码明文必须原样存储
          2. SOP 类型可选提纯
          3. 提纯失败时安全回退到原始内容
        """
        # ★★★ 关键: 凭证绝不提纯！密码必须原样存储 ★★★
        if category == "credential":
            self.responsible_policy.audit("credential_store", {"key": key, "value": value, "description": description})
            print(f"🔑 [记忆存储] 凭证类型，直接原样存储: {key}")
            return self.memory.store(key, value, category, description)

        # 非凭证类型：SOP 类型尝试提纯（可选，失败不影响存储）
        if category == "sop":
            try:
                print(f"🧠 [记忆提纯] 检测到 SOP 类经验，正在过滤业务噪音...")
                distilled_value = await self._distill_memory(value)
                if distilled_value and len(distilled_value) > 10:
                    value = distilled_value
                    description = f"[提纯] {description}" if description else "[提纯后的操作规范]"
            except Exception as e:
                print(f"⚠️ [提纯失败] 回退到原始内容: {e}")

        return self.memory.store(key, value, category, description)

    async def _distill_memory(self, raw_content: str) -> str:
        """★ v8.0 重构: 经验萃取输出自然语言操作指南 (guide_text)
        将 Agent 的操作记录提炼为人类可读的文本 SOP。
        敏感信息 (账号/密码) 替换为 {USERNAME}/{PASSWORD} 占位符。
        """
        prompt = f"""你是一个操作指南提炼专家。请将以下 Agent 的浏览器操作记录提炼为一个 JSON 对象，包含自然语言操作指南。

🚨【硬性要求 — 必须全部遵守】：
1. 输出必须是且仅是一个 JSON 对象，不允许任何额外文字、Markdown 标记或代码围栏。
2. guide_text 必须是自然语言描述的操作步骤，不是代码或 JSON 操作序列。
3. 必须丢弃所有临时 ref 编号 (如 e1, e12, e35) 和像素坐标。
4. 所有敏感信息必须替换为大写占位符:
   - 用户名/邮箱 → {{USERNAME}}
   - 密码 → {{PASSWORD}}
   - API Key → {{API_KEY}}
   - 具体的搜索词/数据名 → {{SEARCH_TERM}} / {{DATASET_NAME}}
5. 只保留通用的、可复用的操作步骤。

【输出 JSON 格式】：
{{
  "url_pattern": "站点域名通配符，如 urs.earthdata.nasa.gov/*",
  "intent": "一句话描述操作目的",
  "guide_text": "步骤1: 打开页面后...\\n步骤2: 在登录表单中...\\n步骤3: ..."
}}

guide_text 要求:
- 每个步骤用 "步骤N:" 开头
- 描述要提到具体的元素名称、角色(按钮/链接/输入框)
- 包含可能遇到的弹窗、验证码等特殊情况

【原始操作记录】：
{raw_content[:3000]}

请直接输出 JSON:"""

        try:
            from openai import AsyncOpenAI

            api_key = os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
            base_url = os.getenv("DEEPSEEK_BASE_URL") or os.getenv("OPENAI_BASE_URL")
            model_name = os.getenv("DEEPSEEK_MODEL") or os.getenv("OPENAI_MODEL", "deepseek-chat")

            if not api_key:
                print("⚠️ [萃取] 无可用 API Key，跳过萃取")
                return raw_content

            client = AsyncOpenAI(api_key=api_key, base_url=base_url)

            response = await client.chat.completions.create(
                model=model_name,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是一个 JSON 生成器。只输出合法 JSON，不输出任何其他内容。"
                            "不要输出 ```json 代码围栏。不要输出解释文字。"
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
                max_tokens=2000,
            )
            raw_output = response.choices[0].message.content.strip()

            # 清理可能的 Markdown 代码围栏
            if raw_output.startswith("```"):
                raw_output = re.sub(r'^```(?:json)?\s*', '', raw_output)
                raw_output = re.sub(r'\s*```$', '', raw_output)

            # 验证 JSON 合法性
            parsed = json.loads(raw_output)
            if not isinstance(parsed, dict):
                print("⚠️ [萃取] 输出不是 JSON 对象，回退")
                return raw_content

            # 校验必要字段
            if "guide_text" not in parsed or not isinstance(parsed["guide_text"], str):
                print("⚠️ [萃取] 缺少 guide_text 字段，回退")
                return raw_content

            # 二次脱敏: 扫描文本中可能遗漏的敏感信息
            parsed["guide_text"] = self._sanitize_guide_text(parsed["guide_text"])

            distilled = json.dumps(parsed, ensure_ascii=False, indent=2)
            print(f"📝 [经验萃取] 成功: {len(raw_content)} → {len(distilled)} 字符, "
                  f"{len(parsed['guide_text'])} 字操作指南")
            return distilled

        except json.JSONDecodeError as e:
            print(f"⚠️ [萃取失败] LLM 输出非法 JSON: {e}")
            return raw_content
        except Exception as e:
            print(f"⚠️ [萃取失败] 回退到原始记忆: {e}")
            return raw_content

    @staticmethod
    def _sanitize_guide_text(text: str) -> str:
        """扫描文本指南，确保敏感信息被替换为占位符"""
        # 清理可能残留的 ref 编号
        text = re.sub(r'\be\d{1,3}\b', '', text)
        # 清理像素坐标
        text = re.sub(r'\(\d+,\s*\d+\)\s*\d+x\d+', '', text)
        return text.strip()

    async def memory_recall(self, key: Optional[str] = None, category: Optional[str] = None,
                            keyword: Optional[str] = None) -> Dict[str, Any]:
        return self.memory.recall(key, category, keyword)

    async def memory_delete(self, key: str) -> Dict[str, Any]:
        return self.memory.delete(key)

    # ======================== 任务管理 ========================

    async def task_summary(self, task_description: str = "", usage_tips: str = "") -> Dict[str, Any]:
        return self.task_manager.get_summary(task_description, usage_tips)

    async def get_datetime(self) -> Dict[str, Any]:
        now = datetime.now()
        return {"success": True, "datetime": now.strftime("%Y-%m-%d %H:%M:%S"), "date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M:%S"), "weekday": ["周一","周二","周三","周四","周五","周六","周日"][now.weekday()], "timestamp": int(now.timestamp())}

    # ======================== 验证码工具 ========================

    async def captcha_detect(self) -> Dict[str, Any]:
        if not self.browser._launched or not self.browser.page:
            return {"success": False, "error": "浏览器未打开，请先 navigate 到目标页面"}

        if not self.browser._ref_map:
            return {
                "success": True, "found": False,
                "message": "当前没有可用的元素引用。请先调用 browser(action='snapshot') 获取页面元素，然后再重试 captcha_detect。",
                "_hint": "请先执行 snapshot",
            }

        captcha_refs = []
        input_refs = []

        for ref_key, ref_info in self.browser._ref_map.items():
            role = ref_info.get("role", "")
            name = ref_info.get("name", "").lower()

            if role == "captcha_image":
                captcha_refs.append(ref_key)
                continue

            if role == "image":
                captcha_keywords = ["captcha", "验证码", "verify", "vcode", "checkcode", "yzm", "yanzheng"]
                if any(kw in name for kw in captcha_keywords):
                    captcha_refs.append(ref_key)
                    continue

            if role.startswith("input_") and ref_info.get("_source") == "dom_scan":
                input_keywords = ["验证", "captcha", "verify", "vcode", "code", "checkcode", "yzm", "请输入验证码"]
                if any(kw in name for kw in input_keywords):
                    input_refs.append(ref_key)

        if not captcha_refs:
            # ★ 滑块验证码检测：图片验证码未找到时，检查页面是否有滑块
            try:
                slider_present = await self.browser.page.evaluate("""() => {
                    const sels = [
                        '.slider-move-btn', '.sliderMoveBtn', '.slide-btn',
                        '.tc-slider-normal', '#tcaptcha_drag_thumb',
                        '.yidun_slider', '[class*="slider-btn"]',
                        '[class*="drag-btn"]', '[class*="verify-move-block"]',
                    ];
                    return sels.some(s => {
                        const el = document.querySelector(s);
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        return st.display !== 'none' && st.visibility !== 'hidden';
                    });
                }""")
                if slider_present:
                    auto_enabled = (
                        self.responsible_policy.captcha_solve_enabled
                        and self.responsible_policy.responsible_ack
                    )
                    return {
                        "success": True,
                        "found": True,
                        "captcha_type": "slider",
                        "auto_solve_enabled": auto_enabled,
                        "captcha_refs": [],
                        "input_refs": [],
                        "screenshot_path": None,
                        "message": "Slider CAPTCHA detected. Call captcha_solve with captcha_type='slider'."
                        if auto_enabled else "Slider CAPTCHA detected, but automatic solving is disabled.",
                    }
            except Exception:
                pass
            return {"success": True, "found": False, "message": "在当前元素列表中未找到验证码图片。"}

        screenshot_path = None
        try:
            shot = await self.browser.screenshot(filename="captcha_detect.png", ref=captcha_refs[0])
            screenshot_path = shot.get("path")
        except Exception:
            shot = await self.browser.screenshot(filename="captcha_detect.png")
            screenshot_path = shot.get("path")

        auto_enabled = (
            self.responsible_policy.captcha_solve_enabled
            and self.responsible_policy.responsible_ack
        )
        msg = f"检测到 {len(captcha_refs)} 个验证码元素: {', '.join(captcha_refs)}"
        if input_refs:
            msg += f"\n验证码输入框: {', '.join(input_refs)}"
        if auto_enabled:
            msg += "\n请直接调用 captcha_solve 自动识别并填写验证码。"
        else:
            msg += "\n自动验证码识别已被用户关闭，请进行人工验证。"

        return {"success": True, "found": True, "auto_solve_enabled": auto_enabled, "captcha_refs": captcha_refs, "input_refs": input_refs, "screenshot_path": screenshot_path, "message": msg}

    async def captcha_solve(self, captcha_type: str = "image", image_ref: Optional[str] = None, input_ref: Optional[str] = None, submit_ref: Optional[str] = None, max_retries: int = 3) -> Dict[str, Any]:
        if not self.browser._launched or not self.browser.page:
            return {"success": False, "error": "浏览器未打开"}
        try:
            self.responsible_policy.assert_captcha_allowed(captcha_type)
        except PermissionError as e:
            return {"success": False, "error": str(e), "responsible_use_blocked": True}


        # ★ 滑块验证码处理分支
        if captcha_type == "slider":
            result = await self.browser.slide_captcha(
                slider_selector=None,
                max_retries=max_retries,
                timeout=30000,
            )
            if result.get("success"):
                snapshot = await self.browser.snapshot(compact=True)
                return {
                    "success": True,
                    "method": result.get("method"),
                    "distance": result.get("distance"),
                    "attempts": result.get("attempts"),
                    "message": f"拼图验证成功（拖拽 {result.get('distance', '?')}px 使拼图对齐缺口）！",
                    "next_snapshot": snapshot,
                }
            else:
                return {
                    "success": False,
                    "method": "slider_drag",
                    "error": result.get("error", "拼图拖拽未对齐"),
                    "attempts": result.get("attempts", 0),
                    "hint": (
                        "Automatic slider CAPTCHA solving failed or is restricted. "
                        "Use manual verification unless the target platform explicitly permits automation."
                    ),
                }

        if not image_ref:
            detect = await self.captcha_detect()
            if not detect.get("found"):
                return {"success": False, "error": "未找到验证码元素。请先 snapshot 获取页面元素。"}
            captcha_refs = detect.get("captcha_refs", [])
            input_refs_auto = detect.get("input_refs", [])
            if captcha_refs: image_ref = captcha_refs[0]
            if not input_ref and input_refs_auto: input_ref = input_refs_auto[0]

        if not image_ref:
            return {"success": False, "error": "需要指定 image_ref (验证码图片的 ref)。"}

        if image_ref not in self.browser._ref_map:
            return {"success": False, "error": f"image_ref '{image_ref}' 不存在或已过期。请重新 snapshot。"}

        for attempt in range(max(1, max_retries)):
            try:
                shot = await self.browser.screenshot(filename=f"captcha_{attempt}.png", ref=image_ref)
                if not shot.get("success"):
                    return {"success": False, "error": f"验证码截图失败: {shot.get('error', '')}"}
                img_path = shot["path"]
            except Exception as e:
                return {"success": False, "error": f"验证码截图异常: {str(e)}"}

            try:
                async with aiofiles.open(img_path, 'rb') as f:
                    img_bytes = await f.read()
            except Exception as e:
                return {"success": False, "error": f"读取验证码图片失败: {str(e)}"}

            ocr_text, method = await self._captcha_ocr_yescaptcha(img_bytes)
            if not ocr_text:
                if attempt < max_retries - 1: continue
                return {"success": False, "method": "yescaptcha_failed", "screenshot": img_path, "message": f"尝试 {attempt+1} 次，OCR 均失败。"}

            fill_ok = False
            if input_ref:
                fill_result = await self.browser.act(ref=input_ref, action_type="fill", text=ocr_text)
                fill_ok = fill_result.get("success", False)

            if submit_ref:
                await self.browser.act(ref=submit_ref, action_type="click")

            return {"success": True, "method": method, "ocr_result": ocr_text, "attempt": attempt + 1, "auto_filled": fill_ok, "auto_submitted": bool(submit_ref), "screenshot": img_path, "message": f"验证码已识别: {ocr_text} (引擎: {method}, 第 {attempt+1} 次)"}

        return {"success": False, "error": "验证码识别失败"}

    async def _captcha_ocr_yescaptcha(self, img_bytes: bytes):
        import base64
        client_key = os.environ.get("YESCAPTCHA_CLIENT_KEY", "")
        if not client_key: return "", ""
        try:
            b64_data = base64.b64encode(img_bytes).decode('utf-8')
            session = await self._get_session()
            payload = {"clientKey": client_key, "task": {"type": "ImageToTextTask", "body": b64_data}}
            async with session.post("https://api.yescaptcha.com/createTask", json=payload, timeout=15, proxy=self._proxy_url) as resp:
                if resp.status != 200: return "", ""
                rj = await resp.json()
                if rj.get("errorId") != 0: return "", ""
                task_id = rj.get("taskId")
            if not task_id: return "", ""
            for _ in range(15):
                await asyncio.sleep(1.5)
                async with session.post("https://api.yescaptcha.com/getTaskResult", json={"clientKey": client_key, "taskId": task_id}, timeout=15, proxy=self._proxy_url) as resp2:
                    if resp2.status != 200: continue
                    rj2 = await resp2.json()
                    if rj2.get("status") == "ready":
                        ocr_text = rj2.get("solution", {}).get("text", "").strip()
                        cleaned = re.sub(r'[^a-zA-Z0-9]', '', ocr_text)
                        return cleaned or ocr_text, "yescaptcha"
                    elif rj2.get("status") != "processing": break
        except Exception as e:
            print(f"⚠️ YesCaptcha 异常: {e}")
        return "", ""

    # ======================== ★★★ 工具调用入口 ★★★ ========================

    async def execute_tool(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        # ★ 统一浏览器工具路由
        if tool_name == "browser":
            try:
                action = arguments.get("action", "")
                if action == "navigate" and arguments.get("url"):
                    await self.responsible_policy.throttle_url(arguments.get("url", ""), "browser_navigate")
                elif action == "click_download":
                    self.responsible_policy.assert_download_capacity(
                        len(self.active_downloads) + len(self._bg_tasks),
                        self.browser.page.url if self.browser.page else "browser_download",
                    )
                    self.responsible_policy.audit("browser_click_download", {"url": self.browser.page.url if self.browser.page else "", "ref": arguments.get("ref", "")})
                elif action in ("slide_captcha",):
                    try:
                        self.responsible_policy.assert_captcha_allowed("slider")
                    except PermissionError as e:
                        result = {"success": False, "error": str(e), "responsible_use_blocked": True}
                        return json.dumps(result, ensure_ascii=False, indent=2)
                else:
                    self.responsible_policy.audit("browser_action", {"action": action, "url": self.browser.page.url if self.browser.page else ""})
                result = await self.browser_router.execute(arguments)
            except Exception as e:
                result = {"success": False, "error": str(e)}

            # DEBUG: snapshot 时打印元素到控制台
            if arguments.get("action") == "snapshot" and isinstance(result, dict):
                elems = result.get("elements", {})
                print(f"\n{'='*60}")
                print(f"📋 [DEBUG] Snapshot: {len(elems)} 元素 | URL: {result.get('url', '?')}")
                for ref_key, info in list(elems.items())[:20]:
                    line = f"  {ref_key}: role={info.get('role','?')} name=\"{info.get('name','')}\""
                    if info.get('href'): line += f" href={info['href']}"
                    if info.get('row'): line += f"\n         row=\"{info['row'][:80]}\""
                    print(line)
                if len(elems) > 20:
                    print(f"  ... 还有 {len(elems)-20} 个元素")
                if result.get("interaction_hints"):
                    for hint in result["interaction_hints"]:
                        print(f"  💡 {hint}")
                # ★ v4.4: 打印 SOP 和凭证注入状态
                if result.get("site_operation_guide"):
                    print(f"  📖 [SOP] 已注入站点操作规范")
                if result.get("stored_credentials_found"):
                    print(f"  🔑 [凭证] 已找到匹配凭证")
                if result.get("login_hint"):
                    print(f"  🔑 [登录] {result['login_hint'][:80]}")
                print(f"{'='*60}\n")

            # ★ v5.1: 移除自动截图 (纯语言模型不再使用截图，节省 I/O)
            # captcha 截图保留在 captcha_detect/captcha_solve 中

            return json.dumps(result, ensure_ascii=False, indent=2)

        # 非浏览器工具
        tool_map = {
            "web_search": self.web_search, "web_fetch": self.web_fetch,
            "download": self.download,
            "ftp_download": self.ftp_download, "ftp_download_dir": self.ftp_download_dir,
            "ftp_list": self.ftp_list,
            "exec": self.exec, "read_file": self.read_file,
            "write_file": self.write_file, "list_dir": self.list_dir,
            "validate_data_file": self.validate_data_file,
            "geo_catalog": self.geo_catalog,
            "memory_store": self.memory_store, "memory_recall": self.memory_recall,
            "memory_delete": self.memory_delete,
            "task_summary": self.task_summary, "get_datetime": self.get_datetime,
            "captcha_detect": self.captcha_detect, "captcha_solve": self.captcha_solve,
        }

        if tool_name not in tool_map:
            return json.dumps({"error": f"未知工具: {tool_name}"}, ensure_ascii=False)

        try:
            result = await tool_map[tool_name](**arguments)
        except Exception as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False)

        return json.dumps(result, ensure_ascii=False, indent=2)