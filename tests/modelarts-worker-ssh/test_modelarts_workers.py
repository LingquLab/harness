import ast
import hashlib
import importlib.util
import io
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
00000000-0000-4000-8000-000000000001
作业状态
运行中
SSH 远程开发
密钥对example_keypair

ssh://root@entry.modelarts.example.com:31000

工作目录
/home/ma-user/modelarts/user-job-dir

实例数
4
计算节点信息
worker-0: 192.0.2.10
worker-1: 192.0.2.11
worker-2: 192.0.2.12
worker-3: 192.0.2.13
"""


class ModelArtsWorkerSshTests(unittest.TestCase):
    def test_parse_full_four_worker_job_page(self):
        parsed = MOD.parse_job_text(SAMPLE_PAGE)
        self.assertEqual(parsed["job_id"], "00000000-0000-4000-8000-000000000001")
        self.assertEqual(parsed["key_pair"], "example_keypair")
        self.assertEqual(parsed["entry"]["user"], "root")
        self.assertEqual(parsed["entry"]["host"], "entry.modelarts.example.com")
        self.assertEqual(parsed["entry"]["port"], 31000)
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
        text = "密钥对 example_keypair\nssh://root@entry.example.com:31000\n实例数\n8\n"
        parsed = MOD.parse_job_text(text)
        self.assertEqual(parsed["worker_count"], 8)
        self.assertEqual(parsed["workers"], [])
        self.assertEqual(parsed["warnings"], [])

    def test_find_private_key_prefers_exact_and_skips_pub_and_ssh_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            ssh_dir = Path(tmp)
            (ssh_dir / "example_keypair.pub").write_text("ssh-rsa AAA", encoding="utf-8")
            (ssh_dir / "known_hosts").write_text("host key", encoding="utf-8")
            (ssh_dir / "example_keypair_extra.pem").write_text("extra", encoding="utf-8")
            exact = ssh_dir / "example_keypair.pem"
            exact.write_text("exact", encoding="utf-8")
            self.assertEqual(MOD.find_private_key("example_keypair", [ssh_dir]), exact)

    def test_build_remote_script_is_valid_python_with_dual_topology_and_nfs_probe(self):
        parsed = MOD.parse_job_text(SAMPLE_PAGE)
        script = MOD.build_remote_script(
            parsed["workers"],
            30000,
            30200,
            31000,
            exec_cmd=None,
            selected_workers=None,
            job_id=parsed["job_id"],
        )
        ast.parse(script)
        self.assertIn("/root/.ssh/config", script)
        self.assertIn("shared_nfs_mounts", script)
        self.assertIn("MA_JOB_START_TIME", script)

    def test_workspace_user_and_chronological_zero_conflict_layout(self):
        env = {"USERNAME": "alice_win", "USER": "shared_linux"}
        self.assertEqual(MOD.resolve_workspace_user(None, env=env), "alice_win")
        self.assertEqual(MOD.resolve_workspace_user("bob_override", env=env), "bob_override")
        with self.assertRaises(ValueError):
            MOD.resolve_workspace_user("../escape", env=env)

        # 2026-12-18 14:38:59 UTC+8 == 1797575939
        early_run = MOD.format_run_dir_name("ma-job-ffff0000", start_time_epoch=1797560000)
        later_run = MOD.format_run_dir_name("ma-job-00001111", start_time_epoch=1797575939)
        self.assertLess(early_run, later_run)
        self.assertEqual(later_run, "20261218_143859_ma-job-00001111")

        layout = MOD.compute_workspace_layout(
            nfs_mount="/mnt/sfsturbo",
            win_user="alice_win",
            job_name="ma-job-00001111",
            run_dir_name=later_run,
            worker_names=["worker-0", "worker-1"],
        )
        self.assertEqual(layout["shared_root"], "/mnt/sfsturbo/tilexr")
        self.assertEqual(layout["shared_pkgs_dir"], "/mnt/sfsturbo/tilexr/shared/pkgs")
        self.assertEqual(layout["repos_dir"], "/mnt/sfsturbo/tilexr/workspaces/alice_win/repos")
        self.assertEqual(
            layout["worker_dirs"]["worker-1"]["results"],
            "/mnt/sfsturbo/tilexr/workspaces/alice_win/runs/20261218_143859_ma-job-00001111/nodes/worker-1/results",
        )
        self.assertEqual(
            layout["recommended_env"]["PYTHONPYCACHEPREFIX"],
            "/tmp/tilexr/alice_win/ma-job-00001111/pycache",
        )

    def test_connect_cli_returns_parsed_remote_json(self):
        fake_remote = {
            "ma_job_name": "ma-job-00000000-0000-4000-8000-000000000001",
            "ma_job_start_time": 1797575939,
            "shared_nfs_mounts": [{"mountpoint": "/mnt/sfsturbo", "fstype": "nfs", "size": "50T", "avail": "20T", "writable": True}],
            "worker_count": 4,
            "queried_count": 2,
            "all_ok": True,
            "workers": [
                {"name": "worker-0", "ip": "192.0.2.10", "ssh_target": "198.51.100.10", "ssh_port": 2222, "discovery": "ssh_config", "ok": True, "hostname": "node-0", "npu_count": 8},
                {"name": "worker-1", "ip": "192.0.2.11", "ssh_target": "198.51.100.11", "ssh_port": 2222, "discovery": "ssh_config", "ok": True, "hostname": "node-1", "npu_count": 8},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_file = root / "job.txt"
            job_file.write_text(SAMPLE_PAGE, encoding="utf-8")
            key_file = root / "example_keypair.pem"
            key_file.write_text("dummy", encoding="utf-8")
            completed = subprocess.CompletedProcess(
                args=["ssh"],
                returncode=0,
                stdout="banner\n__MA_JSON__" + json.dumps(fake_remote) + "\n",
                stderr="",
            )
            buf = io.StringIO()
            with patch.object(MOD.subprocess, "run", return_value=completed) as mock_run, patch("sys.stdout", buf):
                rc = MOD.main(["connect", "--input", str(job_file), "--key-file", str(key_file), "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["shared_nfs_mounts"][0]["mountpoint"], "/mnt/sfsturbo")
            called_argv = mock_run.call_args.args[0]
            self.assertIn("31000", called_argv)
            self.assertIn(str(key_file), called_argv)
            self.assertIn("root@entry.modelarts.example.com", called_argv)

    def test_init_workspace_cli_builds_single_writer_and_per_worker_local_dirs(self):
        connect_payload = {
            "ma_job_name": "ma-job-00000000-0000-4000-8000-000000000001",
            "ma_job_start_time": 1797575939,
            "shared_nfs_mounts": [{"mountpoint": "/mnt/sfsturbo", "fstype": "nfs", "size": "50T", "avail": "20T", "writable": True}],
            "worker_count": 2,
            "queried_count": 2,
            "all_ok": True,
            "workers": [
                {"name": "worker-0", "ip": "192.0.2.10", "ssh_target": "192.0.2.10", "ssh_port": 30011, "ok": True},
                {"name": "worker-1", "ip": "192.0.2.11", "ssh_target": "192.0.2.11", "ssh_port": 30012, "ok": True},
            ],
        }
        init_payload = {
            "run_dir_name": "20261218_143859_ma-job-00000000-0000-4000-8000-000000000001",
            "run_dir": "/mnt/sfsturbo/tilexr/workspaces/alice/runs/20261218_143859_ma-job-00000000-0000-4000-8000-000000000001",
            "local_init": [{"name": "worker-0", "ok": True, "err": ""}, {"name": "worker-1", "ok": True, "err": ""}],
            "all_local_ok": True,
        }
        responses = [
            subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps(connect_payload) + "\n", ""),
            subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps(init_payload) + "\n", ""),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_file = root / "job.txt"
            job_file.write_text(SAMPLE_PAGE, encoding="utf-8")
            key_file = root / "example_keypair.pem"
            key_file.write_text("dummy", encoding="utf-8")
            buf = io.StringIO()
            with patch.object(MOD.subprocess, "run", side_effect=responses) as mock_run, patch("sys.stdout", buf):
                rc = MOD.main(["init-workspace", "--input", str(job_file), "--key-file", str(key_file), "--user", "alice"])
            self.assertEqual(rc, 0)
            sent_init_script = mock_run.call_args_list[1].kwargs["input"]
            ast.parse(sent_init_script)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["all_ok"])
            self.assertEqual(out["layout"]["shared_root"], "/mnt/sfsturbo/tilexr")
            self.assertIn("worker-1", out["layout"]["worker_dirs"])

    def test_upload_repo_uses_tar_ssh_and_pkg_uses_worker1_proxyjump_with_sha256(self):
        connect_payload = {
            "ma_job_name": "ma-job-00000000-0000-4000-8000-000000000001",
            "ma_job_start_time": 1797575939,
            "shared_nfs_mounts": [{"mountpoint": "/mnt/sfsturbo", "fstype": "nfs", "size": "50T", "avail": "20T", "writable": True}],
            "worker_count": 2,
            "queried_count": 2,
            "all_ok": True,
            "workers": [
                {"name": "worker-0", "ip": "192.0.2.10", "ssh_target": "198.51.100.10", "ssh_port": 2222, "ok": True},
                {"name": "worker-1", "ip": "192.0.2.11", "ssh_target": "198.51.100.11", "ssh_port": 2222, "ok": True},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_file = root / "job.txt"
            job_file.write_text(SAMPLE_PAGE, encoding="utf-8")
            key_file = root / "example_keypair.pem"
            key_file.write_text("dummy", encoding="utf-8")

            # 1) Directory upload via tar | ssh stdin
            repo_dir = root / "demo_repo"
            (repo_dir / ".git").mkdir(parents=True)
            (repo_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (repo_dir / "src").mkdir()
            (repo_dir / "src" / "kernel.py").write_text("print('ok')\n", encoding="utf-8")

            dir_responses = [
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps(connect_payload) + "\n", ""),
                subprocess.CompletedProcess(["ssh"], 0, b"banner\n__MA_UPLOAD_OK__\n", b""),
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps({"refreshed": 1}) + "\n", ""),
            ]
            buf_dir = io.StringIO()
            with patch.object(MOD.subprocess, "run", side_effect=dir_responses), patch("sys.stdout", buf_dir):
                rc_dir = MOD.main(["upload", "--input", str(job_file), "--key-file", str(key_file), "--src", str(repo_dir), "--user", "alice"])
            self.assertEqual(rc_dir, 0)
            res_dir = json.loads(buf_dir.getvalue())
            self.assertEqual(res_dir["mode"], "tar-ssh-stdin")
            self.assertEqual(res_dir["remote_dest"], "/mnt/sfsturbo/tilexr/workspaces/alice/repos/demo_repo")

            # 2) Large package file upload via worker-1 ProxyCommand sftp reput + sha256 atomic rename
            pkg_file = root / "Ascend-cann-sample.run"
            payload = b"cann-binary-payload"
            pkg_file.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            pkg_responses = [
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps(connect_payload) + "\n", ""),
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps({"already_valid": False, "part_offset": 5}) + "\n", ""),
                subprocess.CompletedProcess(["sftp"], 0, "", ""),
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps({"ok": True, "sha256": expected_sha}) + "\n", ""),
            ]
            buf_pkg = io.StringIO()
            with (
                patch.object(MOD, "find_openssh_tool", side_effect=lambda n: f"/usr/bin/{n}"),
                patch.object(MOD.subprocess, "run", side_effect=pkg_responses) as mock_pkg_run,
                patch("sys.stdout", buf_pkg),
            ):
                rc_pkg = MOD.main(["upload", "--input", str(job_file), "--key-file", str(key_file), "--src", str(pkg_file), "--kind", "pkg", "--user", "alice"])
            self.assertEqual(rc_pkg, 0)
            res_pkg = json.loads(buf_pkg.getvalue())
            self.assertEqual(res_pkg["mode"], "proxyjump-sftp-reput-via-worker-1")
            self.assertEqual(res_pkg["remote_dest"], "/mnt/sfsturbo/tilexr/shared/pkgs/Ascend-cann-sample.run")
            self.assertEqual(res_pkg["sha256"], expected_sha)
            sftp_call = mock_pkg_run.call_args_list[2]
            sftp_argv = sftp_call.args[0]
            self.assertIn(f".part.alice.{expected_sha[:12]}", sftp_call.kwargs["input"])
            self.assertTrue(any("ProxyCommand=" in a and "-W %h:%p" in a for a in sftp_argv))
            self.assertIn("root@198.51.100.11", sftp_argv)

            # 3) Single-worker job falls back to resumable SSH stdin byte-offset stream
            single_connect = {
                **connect_payload,
                "worker_count": 1,
                "queried_count": 1,
                "workers": [connect_payload["workers"][0]],
            }
            stream_responses = [
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps(single_connect) + "\n", ""),
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps({"already_valid": False, "part_offset": 4}) + "\n", ""),
                subprocess.CompletedProcess(["ssh"], 0, b"__APPEND_OK__\n", b""),
                subprocess.CompletedProcess(["ssh"], 0, "__MA_JSON__" + json.dumps({"ok": True, "sha256": expected_sha}) + "\n", ""),
            ]
            buf_stream = io.StringIO()
            with patch.object(MOD.subprocess, "run", side_effect=stream_responses), patch("sys.stdout", buf_stream):
                rc_stream = MOD.main(["upload", "--input", str(job_file), "--key-file", str(key_file), "--src", str(pkg_file), "--kind", "pkg", "--user", "alice"])
            self.assertEqual(rc_stream, 0)
            self.assertEqual(json.loads(buf_stream.getvalue())["mode"], "ssh-stdin-resumable-stream")


if __name__ == "__main__":
    unittest.main()
