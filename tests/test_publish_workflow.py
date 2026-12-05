import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


PUBLISHER = Path(__file__).resolve().parents[1] / ".github/scripts/publish_history.py"


class HistoryPublishingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        (self.root / "data").mkdir()
        (self.root / "data/history.json").write_text("initial history", encoding="utf-8")
        (self.root / "data/cities.json").write_text("initial cities", encoding="utf-8")
        (self.root / "config.json").write_text("initial config", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.git("branch", "remote-main")
        spec = importlib.util.spec_from_file_location("publish_history", PUBLISHER)
        self.publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.publisher)

    def git(self, *args, **kwargs):
        return subprocess.run(["git", *args], cwd=self.root, check=kwargs.pop("check", True),
                              **kwargs)

    def transport(self, *args, **kwargs):
        if args[0] == "fetch":
            commit = self.git("rev-parse", "remote-main", capture_output=True, text=True).stdout
            (self.root / ".git/FETCH_HEAD").write_text(commit, encoding="ascii")
        elif args[0] == "push":
            self.assertEqual(args, ("push", "origin", "HEAD:refs/heads/main"))
            self.git("merge-base", "--is-ancestor", "remote-main", "HEAD")
            self.git("update-ref", "refs/heads/remote-main", "HEAD")
        else:
            return self.git(*args, **kwargs)

    def publish(self):
        env = {"GITHUB_REF_NAME": "main", "GITHUB_REF_TYPE": "branch"}
        with patch.dict(os.environ, env), patch.object(self.publisher, "git", self.transport):
            self.publisher.main()

    def remote_file(self, path):
        return self.git("show", f"remote-main:{path}", capture_output=True, text=True).stdout.strip()

    def test_publish_only_generated_paths(self):
        (self.root / "data/history.json").write_text("new history", encoding="utf-8")
        (self.root / "config.json").write_text("local accidental edit", encoding="utf-8")
        self.publish()
        self.assertEqual(self.remote_file("data/history.json"), "new history")
        self.assertEqual(self.remote_file("config.json"), "initial config")

    def test_remote_config_edit_cannot_be_overwritten(self):
        self.git("switch", "remote-main")
        (self.root / "config.json").write_text("new config", encoding="utf-8")
        self.git("commit", "-am", "user config")
        self.git("switch", "main")
        (self.root / "data/history.json").write_text("stale history", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "branch moved"):
            self.publish()
        self.assertEqual(self.remote_file("config.json"), "new config")
        self.assertEqual(self.remote_file("data/history.json"), "initial history")
