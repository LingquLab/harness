import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "plugins"
    / "modelarts-worker-ssh"
    / "skills"
    / "modelarts-worker-ssh"
    / "scripts"
    / "modelarts_workers.py"
)

SPEC = importlib.util.spec_from_file_location("modelarts_workers", SCRIPT_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


SAMPLE_PAGE = """
作业ID
df06efb9-be7f-415d-8fe5-4a012a622f21
作业状态
运行中
SSH 远程开发
密钥对public_huabei3_fp8

ssh://root@csbjupyter.siye.cn-north-12g.console-his.huaweicloud.com:31369

工作目录
/home/ma-user/modelarts/user-job-dir

实例数
4
计算节点信息
worker-0: 10.129.108.207
worker-1: 10.129.105.9
worker-2: 10.129.108.76
worker-3: 10.129.109.21
"""


class ModelArtsWorkerSshTests(unittest.TestCase):
    def test_parse_full_four_worker_job_page(self):
        parsed = MOD.parse_job_text(SAMPLE_PAGE)
        self.assertEqual(parsed["job_id"], "df06efb9-be7f-415d-8fe5-4a012a622f21")
        self.assertEqual(parsed["key_pair"], "public_huabei3_fp8")
        self.assertEqual(parsed["entry"]["user"], "root")
        self.assertEqual(parsed["entry"]["host"], "csbjupyter.siye.cn-north-12g.console-his.huaweicloud.com")
        self.assertEqual(parsed["entry"]["port"], 31369)
        self.assertEqual(parsed["working_dir"], "/home/ma-user/modelarts/user-job-dir")
        self.assertEqual(parsed["declared_instance_count"], 4)
        self.assertEqual(parsed["worker_count"], 4)
        self.assertEqual([w["name"] for w in parsed["workers"]], ["worker-0", "worker-1", "worker-2", "worker-3"])
        self.assertEqual(parsed["warnings"], [])

    def test_parse_arbitrary_worker_count_sorted_numerically_and_mismatch_warning(self):
        text = (
            "密钥对: my_key_v2\n"
            "ssh://root@entry.example.com:31001\n"
            "实例数: 2\n"
            "worker-10: 10.0.0.10\n"
            "worker-2: 10.0.0.2\n"
            "worker-0: 10.0.0.0\n"
            "worker-2: 10.0.0.2\n"
        )
        parsed = MOD.parse_job_text(text)
        self.assertEqual(parsed["key_pair"], "my_key_v2")
        self.assertEqual(parsed["worker_count"], 3)
        self.assertEqual([w["name"] for w in parsed["workers"]], ["worker-0", "worker-2", "worker-10"])
        self.assertEqual(len(parsed["warnings"]), 1)

    def test_parse_without_worker_ip_list_uses_declared_instance_count(self):
        text = "密钥对 public_huabei3_fp8\nssh://root@entry.example.com:31369\n实例数\n8\n"
        parsed = MOD.parse_job_text(text)
        self.assertEqual(parsed["worker_count"], 8)
        self.assertEqual(parsed["workers"], [])
        self.assertEqual(parsed["warnings"], [])

    def test_find_private_key_prefers_exact_and_skips_pub(self):
        with tempfile.TemporaryDirectory() as tmp:
            ssh_dir = Path(tmp)
            (ssh_dir / "public_huabei3_fp8.pub").write_text("ssh-rsa AAA", encoding="utf-8")
            (ssh_dir / "public_huabei3_fp8_extra.pem").write_text("extra", encoding="utf-8")
            exact = ssh_dir / "public_huabei3_fp8.pem"
            exact.write_text("exact", encoding="utf-8")
            self.assertEqual(MOD.find_private_key("public_huabei3_fp8", [ssh_dir]), exact)

    def test_connect_cli_returns_parsed_remote_json(self):
        fake_remote = {
            "worker_count": 4,
            "queried_count": 4,
            "all_ok": True,
            "workers": [
                {"name": "worker-0", "ip": "10.129.108.207", "ssh_port": 30011, "discovery": "SSH_CONNECTION", "ok": True, "hostname": "node-0", "npu_count": 8},
                {"name": "worker-1", "ip": "10.129.105.9", "ssh_port": 30012, "discovery": "banner-probe", "ok": True, "hostname": "node-1", "npu_count": 8},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_file = root / "job.txt"
            job_file.write_text(SAMPLE_PAGE, encoding="utf-8")
            key_file = root / "public_huabei3_fp8.pem"
            key_file.write_text("dummy", encoding="utf-8")
            completed = subprocess.CompletedProcess(
                args=["ssh"],
                returncode=0,
                stdout="banner\n__MA_JSON__" + json.dumps(fake_remote) + "\n",
                stderr="",
            )
            with patch.object(MOD.subprocess, "run", return_value=completed) as mock_run:
                rc = MOD.main(["connect", "--input", str(job_file), "--key-file", str(key_file), "--json"])
            self.assertEqual(rc, 0)
            called_argv = mock_run.call_args.args[0]
            self.assertIn("31369", called_argv)
            self.assertIn(str(key_file), called_argv)
            self.assertIn("root@csbjupyter.siye.cn-north-12g.console-his.huaweicloud.com", called_argv)


if __name__ == "__main__":
    unittest.main()
