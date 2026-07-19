import asyncio
import os
import re
import shlex
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


class SandboxRuntimeError(Exception):
    """Raised when a command cannot be executed within the configured sandbox."""


@dataclass(frozen=True)
class SandboxConfig:
    mode: str = "disabled"
    runtime: str = "auto"
    image: str = "geonavigator-sandbox:latest"
    memory: str = "512m"
    cpus: str = "1.0"
    pids_limit: int = 64
    max_timeout: int = 120

    @classmethod
    def from_env(cls) -> "SandboxConfig":
        return cls(
            mode=os.environ.get("GEOAGENT_EXEC_MODE", "disabled").strip().lower(),
            runtime=os.environ.get("GEOAGENT_CONTAINER_RUNTIME", "auto").strip().lower(),
            image=os.environ.get(
                "GEOAGENT_SANDBOX_IMAGE", "geonavigator-sandbox:latest"
            ).strip(),
            memory=os.environ.get("GEOAGENT_SANDBOX_MEMORY", "512m").strip(),
            cpus=os.environ.get("GEOAGENT_SANDBOX_CPUS", "1.0").strip(),
            pids_limit=int(os.environ.get("GEOAGENT_SANDBOX_PIDS", "64")),
            max_timeout=int(os.environ.get("GEOAGENT_SANDBOX_MAX_TIMEOUT", "120")),
        )


class ContainerCommandRunner:
    """Run a small allowlist of validation commands in an ephemeral container."""

    ALLOWED_EXECUTABLES = {"python", "python3"}
    SHELL_SYNTAX = re.compile(r"[;&|><`\r\n]|\$\(")

    def __init__(self, config: Optional[SandboxConfig] = None):
        self.config = config or SandboxConfig.from_env()

    def _runtime_binary(self) -> str:
        requested = self.config.runtime
        candidates = [requested] if requested not in ("", "auto") else ["docker", "podman"]
        for candidate in candidates:
            if candidate in ("docker", "podman") and shutil.which(candidate):
                return candidate
        if requested not in ("", "auto", "docker", "podman"):
            raise SandboxRuntimeError(
                "Unsupported container runtime. Use docker, podman, or auto."
            )
        raise SandboxRuntimeError(
            "No supported container runtime was found. Install Docker or Podman, "
            "then set GEOAGENT_EXEC_MODE=container. Host shell execution is not used as a fallback."
        )

    def parse_command(self, command: str) -> List[str]:
        if not command or not command.strip():
            raise SandboxRuntimeError("Empty command")
        if self.SHELL_SYNTAX.search(command):
            raise SandboxRuntimeError("Shell operators, redirection, and command substitution are not allowed")
        try:
            argv = shlex.split(command, posix=True)
        except ValueError as exc:
            raise SandboxRuntimeError(f"Invalid command syntax: {exc}") from exc
        if not argv:
            raise SandboxRuntimeError("Empty command")
        executable = Path(argv[0]).name.lower()
        if executable not in self.ALLOWED_EXECUTABLES:
            allowed = ", ".join(sorted(self.ALLOWED_EXECUTABLES))
            raise SandboxRuntimeError(f"Executable is not allowed in the sandbox: {executable}. Allowed: {allowed}")
        return argv

    def build_container_args(
        self,
        runtime: str,
        task_dir: Path,
        command_argv: List[str],
        container_name: str,
    ) -> List[str]:
        mount_source = str(task_dir.resolve(strict=True))
        return [
            runtime,
            "run",
            "--pull",
            "never",
            "--rm",
            "--name",
            container_name,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(max(1, self.config.pids_limit)),
            "--memory",
            self.config.memory,
            "--cpus",
            self.config.cpus,
            "--user",
            "65534:65534",
            "--workdir",
            "/workspace",
            "--mount",
            f"type=bind,source={mount_source},target=/workspace,readonly",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            self.config.image,
            *command_argv,
        ]

    async def _remove_container(self, runtime: str, container_name: str) -> None:
        process = await asyncio.create_subprocess_exec(
            runtime,
            "rm",
            "-f",
            container_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await process.communicate()

    async def run(self, command: str, task_dir: Path, timeout: int = 60) -> Dict[str, Any]:
        if self.config.mode != "container":
            raise SandboxRuntimeError(
                "Shell execution is disabled. Set GEOAGENT_EXEC_MODE=container to enable the sandboxed backend."
            )
        task_dir = Path(task_dir).resolve(strict=True)
        if not task_dir.is_dir():
            raise SandboxRuntimeError(f"Task workspace is not a directory: {task_dir}")

        runtime = self._runtime_binary()
        command_argv = self.parse_command(command)
        timeout = max(1, min(int(timeout), max(1, self.config.max_timeout)))
        container_name = f"geonavigator-{uuid.uuid4().hex[:12]}"
        argv = self.build_container_args(runtime, task_dir, command_argv, container_name)

        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            await self._remove_container(runtime, container_name)
            return {
                "success": False,
                "sandboxed": True,
                "runtime": runtime,
                "error": f"Sandbox command timed out ({timeout}s)",
            }

        return {
            "success": process.returncode == 0,
            "sandboxed": True,
            "runtime": runtime,
            "image": self.config.image,
            "command": command,
            "workspace": str(task_dir),
            "network": "disabled",
            "returncode": process.returncode,
            "stdout": stdout.decode("utf-8", errors="replace")[:10000],
            "stderr": stderr.decode("utf-8", errors="replace")[:5000],
        }
