import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox_runtime import ContainerCommandRunner, SandboxConfig, SandboxRuntimeError
from tool_executor import ToolExecutor


TEST_TASK_DIR = Path(__file__).resolve().parents[1] / "workspace" / "sandbox_test_workspace"
TEST_TASK_DIR.mkdir(parents=True, exist_ok=True)
(TEST_TASK_DIR / "downloads").mkdir(exist_ok=True)
(TEST_TASK_DIR / "executor_workspace").mkdir(exist_ok=True)


class ContainerCommandRunnerTests(unittest.TestCase):
    def setUp(self):
        self.config = SandboxConfig(
            mode="container",
            runtime="docker",
            image="geonavigator-sandbox:test",
            memory="256m",
            cpus="0.5",
            pids_limit=32,
            max_timeout=30,
        )
        self.runner = ContainerCommandRunner(self.config)

    def test_accepts_python_validation_command(self):
        self.assertEqual(
            self.runner.parse_command('python verify_data.py "sample file.hdf"'),
            ["python", "verify_data.py", "sample file.hdf"],
        )

    def test_rejects_shell_operators(self):
        for command in (
            "python verify.py && whoami",
            "python verify.py > result.txt",
            "python -c `whoami`",
            "python -c $(whoami)",
        ):
            with self.subTest(command=command):
                with self.assertRaises(SandboxRuntimeError):
                    self.runner.parse_command(command)

    def test_rejects_non_allowlisted_executable(self):
        with self.assertRaises(SandboxRuntimeError):
            self.runner.parse_command("powershell Get-ChildItem")

    def test_container_arguments_enforce_runtime_boundary(self):
        args = self.runner.build_container_args(
            "docker",
            TEST_TASK_DIR,
            ["python", "verify_data.py"],
            "geonavigator-test",
        )
        joined = " ".join(args)
        self.assertIn("--pull never", joined)
        self.assertIn("--network none", joined)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop ALL", joined)
        self.assertIn("--security-opt no-new-privileges", joined)
        self.assertIn("--pids-limit 32", joined)
        self.assertIn("--memory 256m", joined)
        self.assertIn("--cpus 0.5", joined)
        self.assertIn("--user 65534:65534", joined)
        self.assertIn("target=/workspace,readonly", joined)
        self.assertEqual(args[-2:], ["python", "verify_data.py"])

    def test_missing_runtime_never_falls_back_to_host_shell(self):
        with patch("sandbox_runtime.shutil.which", return_value=None):
            with self.assertRaisesRegex(SandboxRuntimeError, "Host shell execution is not used"):
                self.runner._runtime_binary()


class DisabledRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_exec_is_disabled_by_default(self):
        runner = ContainerCommandRunner(SandboxConfig())
        with self.assertRaisesRegex(SandboxRuntimeError, "Shell execution is disabled"):
            await runner.run("python verify_data.py", TEST_TASK_DIR)

    async def test_tool_executor_does_not_fall_back_to_host(self):
        executor = ToolExecutor(
            download_dir=str(TEST_TASK_DIR / "downloads"),
            workspace_dir=str(TEST_TASK_DIR / "executor_workspace"),
            memory_file=str(TEST_TASK_DIR / "memory.json"),
            sandbox_config=SandboxConfig(),
        )
        result = await executor.exec("python verify_data.py")
        self.assertFalse(result["success"])
        self.assertTrue(result["disabled"])
        self.assertIn("validate_data_file", result["error"])
        self.assertFalse(executor.container_enabled)

    async def test_tool_executor_container_switch_is_runtime_configurable(self):
        executor = ToolExecutor(
            download_dir=str(TEST_TASK_DIR / "downloads"),
            workspace_dir=str(TEST_TASK_DIR / "executor_workspace"),
            memory_file=str(TEST_TASK_DIR / "memory.json"),
            sandbox_config=SandboxConfig(),
        )
        enabled = executor.set_container_enabled(True)
        self.assertTrue(enabled["enabled"])
        self.assertTrue(executor.container_enabled)
        disabled = executor.set_container_enabled(False)
        self.assertFalse(disabled["enabled"])
        self.assertFalse(executor.container_enabled)


if __name__ == "__main__":
    unittest.main()