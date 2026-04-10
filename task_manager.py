import re
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List


class TaskManager:
    """下载任务文件夹管理器"""

    def __init__(self, base_download_dir: str = "./downloads"):
        self.base_dir = Path(base_download_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.current_task_dir: Optional[Path] = None
        self.current_task_id: Optional[str] = None
        self.task_files: List[Dict[str, Any]] = []
        self.task_sources: List[str] = []
        self.task_start_time: Optional[datetime] = None

    def start_new_task(self, task_description: str = "") -> str:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_desc = re.sub(r'[^\w\u4e00-\u9fff-]', '_', task_description)[:30].strip('_')
        folder_name = f"task_{timestamp}"
        if safe_desc:
            folder_name = f"task_{timestamp}_{safe_desc}"
        self.current_task_dir = self.base_dir / folder_name
        self.current_task_dir.mkdir(parents=True, exist_ok=True)
        self.current_task_id = folder_name
        self.task_files = []
        self.task_sources = []
        self.task_start_time = datetime.now()
        return str(self.current_task_dir)

    def get_task_dir(self) -> Path:
        if self.current_task_dir is None:
            self.start_new_task()
        return self.current_task_dir

    def record_file(self, filename: str, url: str, size: int,
                    checksum: str = ""):
        self.task_files.append({
            "filename": filename,
            "url": url,
            "size": size,
            "size_mb": round(size / (1024 * 1024), 2),
            "checksum": checksum,
            "downloaded_at": datetime.now().isoformat()
        })
        if url and url not in self.task_sources:
            self.task_sources.append(url)

    def get_summary(self, task_description: str = "",
                    usage_tips: str = "") -> Dict[str, Any]:
        now = datetime.now()
        duration = ""
        if self.task_start_time:
            delta = now - self.task_start_time
            minutes = int(delta.total_seconds() // 60)
            seconds = int(delta.total_seconds() % 60)
            duration = f"{minutes}分{seconds}秒"
        total_size = sum(f["size"] for f in self.task_files)
        total_mb = round(total_size / (1024 * 1024), 2)
        return {
            "success": True,
            "task_id": self.current_task_id or "unknown",
            "task_description": task_description,
            "task_directory": str(self.current_task_dir) if self.current_task_dir else "",
            "start_time": self.task_start_time.isoformat() if self.task_start_time else "",
            "end_time": now.isoformat(),
            "duration": duration,
            "file_count": len(self.task_files),
            "total_size_mb": total_mb,
            "files": self.task_files,
            "sources": self.task_sources,
            "usage_tips": usage_tips,
            "current_datetime": now.strftime("%Y-%m-%d %H:%M:%S")
        }