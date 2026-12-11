"""重启脚本的隔离检查，不停止实际工作台服务。"""

import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


class RestartTest(unittest.TestCase):
    def test_restart_running_and_stopped_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "web_app"
            app.mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[1] / "restart.sh", app / "restart.sh")
            # 假启动脚本只记录调用次数，不占用真实服务的 5555 端口。
            (app / "start.sh").write_text('echo started >> "$(dirname "$0")/starts"\n')
            (root / "uvicorn.py").write_text(
                'from pathlib import Path\nimport time\n'
                'Path("ready").touch()\ntime.sleep(60)\n'
            )
            server = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "web_app.main:app"], cwd=root
            )
            try:
                # 后台回收子进程，避免僵尸进程被脚本误认为仍在运行。
                reaper = threading.Thread(target=server.wait, daemon=True)
                reaper.start()
                for _ in range(100):
                    if (root / "ready").exists():
                        break
                    time.sleep(0.02)
                self.assertTrue((root / "ready").exists())
                result = subprocess.run(
                    ["bash", str(app / "restart.sh")], cwd="/", capture_output=True,
                    text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                reaper.join(timeout=2)
                self.assertEqual(server.returncode, -15)
                # 已停止时也应直接启动；从其他目录调用仍能找到 start.sh。
                subprocess.run(["bash", str(app / "restart.sh")], cwd="/", check=True, timeout=10)
                self.assertEqual((app / "starts").read_text().splitlines(), ["started", "started"])
            finally:
                if server.poll() is None:
                    server.kill()
                server.wait()
