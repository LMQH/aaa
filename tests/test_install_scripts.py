import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
POWERSHELL = shutil.which("pwsh")
TUNA = "https://pypi.tuna.tsinghua.edu.cn/simple"
ALIYUN = "https://mirrors.aliyun.com/pypi/simple"


@unittest.skipIf(os.name == "nt", "替身使用 POSIX 可执行脚本")
class InstallScriptsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="aaa-installer-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "home"
        self.stubs = root / "stubs"
        self.bin = root / "installed bin's"
        for path in (self.stubs, self.bin, self.home):
            path.mkdir()
        self.wheel = root / "sample wheel's.whl"
        self.wheel.touch()
        self.calls = root / "uv-calls"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "AAA_TEST_UV_CALLS": str(self.calls),
            "AAA_TEST_BIN": str(self.bin),
            "AAA_SKIP_SANDBOX_SETUP": "1",
            "NO_COLOR": "1",
        }
        for name in ("UV_DEFAULT_INDEX", "UV_INDEX_URL"):
            self.env.pop(name, None)
        self.stub(self.stubs / "uv", """
if [ "$2" = dir ]; then
    printf '%s\n' "$AAA_TEST_BIN"
else
    printf '%s|%s\n' "${UV_DEFAULT_INDEX:-default}" "$4" >> "$AAA_TEST_UV_CALLS"
    [ "${UV_DEFAULT_INDEX:-default}" = "${AAA_TEST_WORKING_INDEX:-default}" ] || exit 17
fi
""")
        self.stub(self.bin / "aaa", 'printf "aaa v0.0.1\\n"\n')

    @staticmethod
    def stub(path, body):
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run_sh(self, *args):
        return subprocess.run(
            ["/bin/sh", str(SCRIPTS / "install.sh"), *args],
            env=self.env, capture_output=True, text=True, timeout=10,
        )

    def run_ps(self, *args):
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-File", str(SCRIPTS / "install.ps1"), *args],
            env=self.env, capture_output=True, text=True, timeout=15,
        )

    def test_shell_default_failure_prints_executable_mirror_retry_and_keeps_exit_code(self):
        self.env["AAA_TEST_WORKING_INDEX"] = ALIYUN
        version = "v0.0.1"
        result = self.run_sh("--version", version, "--wheel", str(self.wheel))
        self.assertEqual(result.returncode, 17, result.stderr)
        retry = next(line.split("：", 1)[1] for line in result.stderr.splitlines() if "可复制重试" in line)
        self.assertIn("releases/latest/download/install.sh", retry)
        args = shlex.split(retry.split(" | ", 1)[1])
        self.assertEqual(args, ["sh", "-s", "--", "--mirror", "cn", "--version", version, "--wheel", str(self.wheel)])
        self.assertEqual(self.calls.read_text().splitlines(), [f"default|{self.wheel}"])

    def test_shell_mirror_fallback_and_entry_path_with_quoting(self):
        self.env["AAA_TEST_WORKING_INDEX"] = TUNA
        self.stub(self.stubs / "uname", "echo Linux\n")
        self.stub(self.stubs / "bwrap", "exit 1\n")
        result = self.run_sh("--wheel", str(self.wheel), "--mirror", "cn")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), [f"{ALIYUN}|{self.wheel}", f"{TUNA}|{self.wheel}"])
        self.assertIn("受限模式下的命令将逐条向你确认", result.stderr)
        activation = next(line.split("：", 1)[1] for line in result.stdout.splitlines() if "当前终端运行" in line)
        ready = subprocess.run(
            ["/bin/sh", "-c", activation + "\naaa --version"],
            env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual((ready.returncode, ready.stdout.strip()), (0, "aaa v0.0.1"), ready.stderr)
        self.env["PATH"] = f"{self.bin}:{self.env['PATH']}"
        self.assertNotIn("当前终端运行", self.run_sh("--wheel", str(self.wheel), "--mirror", "cn").stdout)

    def test_shell_release_download_failure_is_separate(self):
        self.stub(self.stubs / "curl", "exit 28\n")
        result = self.run_sh("--version", "v0.0.1")
        self.assertEqual(result.returncode, 28)
        self.assertIn("下载 GitHub 发布文件失败", result.stderr)
        self.assertNotIn("--mirror", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_shell_custom_index_attempted_once(self):
        custom = "https://index.invalid/simple"
        result = self.run_sh("--wheel", str(self.wheel), "--index-url", custom, "--mirror", "cn")
        self.assertEqual(result.returncode, 17)
        self.assertEqual(self.calls.read_text().splitlines(), [f"{custom}|{self.wheel}"])
        self.assertNotIn("可复制重试", result.stderr)

    @unittest.skipUnless(POWERSHELL, "需要可执行 PowerShell")
    def test_powershell_mirror_fallback_and_entry_path(self):
        self.env["AAA_TEST_WORKING_INDEX"] = TUNA
        result = self.run_ps("-Wheel", str(self.wheel), "-Mirror", "cn")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), [f"{ALIYUN}|{self.wheel}", f"{TUNA}|{self.wheel}"])
        activation = next(line.split("：", 1)[1] for line in result.stdout.splitlines() if "当前 PowerShell 运行" in line)
        ready = subprocess.run(
            [POWERSHELL, "-NoProfile", "-Command", activation + "\naaa --version"],
            env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual((ready.returncode, ready.stdout.strip()), (0, "aaa v0.0.1"), ready.stderr)

    @unittest.skipUnless(POWERSHELL, "需要可执行 PowerShell")
    def test_powershell_default_failure_has_official_mirror_command(self):
        self.env["AAA_TEST_WORKING_INDEX"] = ALIYUN
        result = self.run_ps("-Version", "v0.0.1", "-Wheel", str(self.wheel))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("安装依赖失败", result.stderr)
        self.assertIn("releases/latest/download/install.ps1", result.stderr)
        self.assertIn("-Mirror cn", result.stderr)
        self.assertIn("-Version 'v0.0.1'", result.stderr)
        joined = " ".join(
            line.split("|", 1)[1].strip() if "|" in line else line.strip()
            for line in result.stderr.splitlines()
        )
        self.assertIn(self.wheel.name.replace("'", "''"), joined)
