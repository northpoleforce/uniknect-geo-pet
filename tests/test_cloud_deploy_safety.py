"""Offline checks: deployment arguments and HTTPS coexist proxy safety; no SSH or service changes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_geo_pet_cloud.sh"


class CloudDeploySafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "log"
        for cmd in ("python3", "node", "sleep"):
            self.stub(cmd, "#!/bin/bash\nexit 0\n")
        self.stub("curl", "#!/bin/bash\nprintf 401\n")
        self.stub("rsync", '#!/bin/bash\necho rsync >> "$MOCK_LOG"\n')
        self.stub(
            "ssh",
            """#!/bin/bash
args=("$@")
printf 'ssh' >> "$MOCK_LOG"
printf ' <%s>' "${args[@]}" >> "$MOCK_LOG"
printf '\\n' >> "$MOCK_LOG"
""",
        )
        self.env = dict(
            os.environ,
            PATH=str(self.bin) + ":" + os.environ["PATH"],
            MOCK_BASE=str(self.base),
            MOCK_LOG=str(self.log),
        )
        self.env.pop("GEO_PET_EXTRA_BROKER", None)

    def stub(self, name, content):
        path = self.bin / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def run_deploy(self, extra=None):
        args = ["test-host", "203.0.113.10", "example.test"]
        if extra is not None:
            args.append(extra)
        return subprocess.run(["bash", str(SCRIPT), *args], env=self.env, text=True, capture_output=True)

    def test_missing_or_invalid_extra_broker_fails_before_remote(self):
        for bad in (None, "", "invalid-broker", "http://evil.test:1883", "bad host:1883", "host:abc", "host:0", "host:65536"):
            self.log.unlink(missing_ok=True)
            result = self.run_deploy(bad)
            self.assertNotEqual(result.returncode, 0, f"expected failure for extra={bad!r}")
            self.assertIn("extra-broker", result.stderr)
            self.assertFalse(self.log.exists(), f"remote command should not run for extra={bad!r}")

    def test_explicit_none_and_custom_broker(self):
        for extra in ("none", "private.example:1883"):
            self.log.unlink(missing_ok=True)
            result = self.run_deploy(extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = self.log.read_text(encoding="utf-8")
            self.assertIn(f"<{extra}>", calls)
            self.assertNotIn("<broker.emqx.io:1883>", calls)
            self.assertIn("rsync", calls)

    def test_unprotected_route_is_not_success(self):
        self.stub("curl", "#!/bin/bash\nprintf 200\n")
        result = self.run_deploy("none")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("401", result.stderr)

    def test_local_copy_of_remote_logic(self):
        # Exercise the heredoc with every absolute config path redirected to
        # this test's temporary directory and all system tools replaced.
        self.stub("python3", f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
        self.stub("curl", "#!/bin/bash\necho '{\"status\":\"ok\"}'\n")
        for cmd in ("ss", "systemctl", "nginx"):
            self.stub(cmd, "#!/bin/bash\nexit 0\n")
        script = SCRIPT.read_text(encoding="utf-8").split("<<'REMOTE_EOF'\n")[1].split("\nREMOTE_EOF")[0]
        self.assertIn("EnvironmentFile=-/etc/default/", script)
        script = script.replace("/etc/", str(self.base / "etc") + "/")
        snippets = self.base / "etc/nginx/snippets"
        snippets.mkdir(parents=True)
        (self.base / "etc/systemd/system").mkdir(parents=True)
        snippet = snippets / "quectel-coexist-geo-pet.conf"
        credentials = self.base / "etc/nginx/geo-pet.htpasswd"

        def invoke():
            return subprocess.run(
                ["bash", "-s", "--", str(self.base), "test", "127.0.0.1", "8096", "https://example.test/pet/", "none"],
                input=script, text=True, capture_output=True, env=self.env,
            )

        self.assertNotEqual(invoke().returncode, 0)
        self.assertFalse(snippet.exists())
        guard = '    auth_basic "Private";\n    auth_basic_user_file /local/custom;\n    deny all;\n'
        snippet.write_text(guard)
        self.assertEqual(invoke().returncode, 0)
        self.assertEqual(snippet.read_text(), guard)
        snippet.write_text("auth_basic off;\n")
        self.assertNotEqual(invoke().returncode, 0)
        self.assertEqual(snippet.read_text(), "auth_basic off;\n")
        snippet.unlink()
        credentials.write_text("placeholder")
        self.stub("nginx", "#!/bin/bash\nexit 1\n")
        self.assertNotEqual(invoke().returncode, 0)
        self.assertFalse(snippet.exists())
        self.stub("nginx", "#!/bin/bash\nexit 0\n")
        self.assertEqual(invoke().returncode, 0)
        self.assertIn('auth_basic "Geo Pet";', snippet.read_text())
        self.assertIn("auth_basic_user_file " + str(credentials), snippet.read_text())
        self.stub("curl", "#!/bin/bash\necho '{\"status\":\"down\"}'\n")
        self.assertNotEqual(invoke().returncode, 0)

    def test_coexist_proxy_requires_https(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertRegex(text, r"location \^~ /pet/ \{\n    if \(\\\$scheme != https\) \{ return 403; \}")


if __name__ == "__main__":
    unittest.main()
