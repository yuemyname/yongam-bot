import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import deploy_private_mac as deploy
from prepare_mac import LABEL, launch_payload


class PrivateMacDeployTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "Library/Application Support/YongamBot"
        self.log = self.root / "logs/watcher.log"
        self.state = self.root / "data/notified.json"
        self.plist = self.home / f"Library/LaunchAgents/{LABEL}.plist"
        for parent in (self.plist.parent, self.log.parent, self.state.parent, self.root / "config"):
            parent.mkdir(parents=True)
        self.state.write_bytes(b'{"notified":{}}')
        self.env = self.root / "config/.env"
        self.settings = (f"TELEGRAM_BOT_TOKEN=test\nTELEGRAM_CHAT_ID=123\nMULTI_MOVIE_ENABLED=true\n"
                         f"STATE_FILE={self.state}\nLOG_FILE={self.log}\nOPEN_ONLY_MODE=true\n")
        self.env.write_text(self.settings)
        self.original = plistlib.dumps(launch_payload(self.root, self.root, sys.executable))
        self.plist.write_bytes(self.original)
        self.log.write_text(deploy.MODE_MARKER + "\n")
        self.loaded = True
        self.fail_new = False
        self.real_run = subprocess.run

    def run_command(self, args, **kwargs):
        if args[0] != "launchctl":
            return self.real_run(args, **kwargs)
        if args[1] == "print":
            return subprocess.CompletedProcess(args, 0 if self.loaded else 1, stdout="  pid = 500\n")
        if args[1] == "bootout":
            self.loaded = False
        elif args[1] == "bootstrap":
            if self.plist.read_bytes() != self.original:
                if self.fail_new:
                    raise subprocess.CalledProcessError(1, args)
                with self.log.open("a") as output:
                    output.write(deploy.MODE_MARKER + "\n")
            self.loaded = True
        else:
            self.fail(f"Unexpected launchctl command {args[1]}")
        return subprocess.CompletedProcess(args, 0)

    def update(self):
        with patch.object(Path, "home", return_value=self.home), patch.object(subprocess, "run", self.run_command):
            with contextlib.redirect_stdout(io.StringIO()):
                return deploy.deploy()

    def test_update_and_monitor(self):
        target, pid, log, cursor = self.update()
        self.assertTrue(self.loaded)
        self.assertTrue(target.endswith("/" + LABEL))
        self.assertEqual(pid, 500)
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job["EnvironmentVariables"]["OPEN_ONLY_MODE"], "false")
        self.assertEqual(job["EnvironmentVariables"]["OPERATOR_DUNE_SWEET"], "false")
        self.assertEqual(job["EnvironmentVariables"]["OPERATOR_SEAT_ALERTS"], "true")
        self.assertIn(str(self.env), job["ProgramArguments"])
        self.assertEqual(self.env.read_text(), self.settings)
        self.assertEqual(json.loads(self.state.read_bytes()), {"notified": {}})
        with log.open("a") as out:
            out.write("좌석 API HTTP 403: 좌석 조회·새 좌석 알림만 1800초 대기\n")
        lines, _ = deploy.new_log_lines(log, cursor)
        self.assertEqual(len(lines), 1)
        self.assertIn("403", lines[0])

    def test_failed_activation_restores_previous_job(self):
        self.fail_new = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assertTrue(self.loaded)
        self.assertEqual(self.plist.read_bytes(), self.original)
        self.assertEqual(self.env.read_text(), self.settings)
