import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "py_modules"))

import claude_sessions as cs  # noqa: E402
import daemon  # noqa: E402
import remote_control as rc  # noqa: E402
import service as svc  # noqa: E402

# Counts its runs, then stays up or exits as the `mode` file says.
FAKE_CLAUDE = r"""#!/bin/sh
dir=$(dirname "$0")
echo run >> "$dir/runs"
printf 'Enable Remote Control? (y/n) '
read answer
[ "$answer" = y ] || exit 1
echo 'https://claude.ai/code/session_01ABC'
[ "$(cat "$dir/mode" 2>/dev/null)" = exit ] && exit 1
sleep 30
"""


def executable(path, text):
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


class BootTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        executable(os.path.join(self.home, "claude"), FAKE_CLAUDE)
        self.events = []
        self.online = True
        env = mock.patch.dict(os.environ)
        env.start()
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        self.addCleanup(env.stop)
        for name, value in (("BACKOFF", (0.05,)), ("ONLINE_RETRY", 0.05)):
            patch = mock.patch.object(svc, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    async def _emit(self, event, payload):
        self.events.append(payload)

    def _service(self, **settings):
        service = svc.Service(
            self.home, svc.settings_path(self.home), self._emit, run_dir=self.home, online=lambda: self.online
        )
        service.settings.update({"claude_path": os.path.join(self.home, "claude"), **settings})
        return service

    def _runs(self):
        try:
            with open(os.path.join(self.home, "runs")) as fh:
                return len(fh.readlines())
        except OSError:
            return 0

    async def _until(self, check):
        for _ in range(100):
            if check():
                return
            await asyncio.sleep(0.05)
        self.fail(f"timed out; events: {self.events}")

    def _running(self, service):
        remote = service.remotes.get(rc.SERVER)
        return bool(remote and remote.status == "running")

    def test_starts_by_default_in_a_trusted_folder_once_online(self):
        async def run():
            self.online = False
            service = self._service()
            await service.start()
            await asyncio.sleep(0.3)
            self.assertEqual(self._runs(), 0)
            self.assertEqual((await service.get_remote(rc.SERVER))["status"], "waiting")
            self.online = True
            await self._until(lambda: self._running(service))
            folder = os.path.join(self.home, "claude-remote")
            self.assertEqual(service.remotes.get(rc.SERVER).cwd, folder)
            with open(os.path.join(self.home, ".claude.json")) as fh:
                self.assertTrue(json.load(fh)["projects"][os.path.realpath(folder)]["hasTrustDialogAccepted"])
            await service.stop()

        asyncio.run(run())

    def test_restarts_until_stopped(self):
        async def run():
            with open(os.path.join(self.home, "mode"), "w") as fh:
                fh.write("exit")
            service = self._service()
            await service.start()
            await self._until(lambda: self._runs() >= 3)
            await service.stop_remote(rc.SERVER)
            runs = self._runs()
            await asyncio.sleep(0.3)
            self.assertEqual(self._runs(), runs)
            await service.stop()

        asyncio.run(run())

    def test_stop_lasts_until_reboot(self):
        async def run():
            service = self._service()
            await service.start_remote(rc.SERVER)
            await self._until(lambda: self._running(service))
            self.assertTrue(await service.stop_remote(rc.SERVER))
            # The service restarts (a plugin update): still stopped.
            again = self._service()
            await again.start()
            self.assertIsNone(again._supervisor)
            # After a reboot /run is empty.
            os.remove(again.state_file)
            await again.start()
            await self._until(lambda: self._running(again))
            await again.stop()

        asyncio.run(run())

    def test_start_at_boot_off(self):
        async def run():
            service = self._service(remote_boot="0")
            await service.start()
            self.assertIsNone(service._supervisor)

        asyncio.run(run())

    def test_backoff_grows(self):
        async def run():
            delays = []
            real_sleep = asyncio.sleep

            async def sleep(seconds):
                delays.append(seconds)
                if len(delays) >= 7:
                    await real_sleep(30)

            service = self._service(claude_path="/missing")
            with mock.patch.object(svc, "BACKOFF", (5, 15, 30, 60, 300)), mock.patch.object(svc.asyncio, "sleep", sleep):
                service._supervise()
                for _ in range(100):
                    if len(delays) >= 7:
                        break
                    await real_sleep(0.02)
                await service.stop()
            self.assertEqual(delays, [5, 15, 30, 60, 300, 300, 300])

        asyncio.run(run())


class TrustTest(unittest.TestCase):
    def test_keeps_the_rest_and_never_overwrites_a_broken_file(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            config = os.path.join(home, ".claude.json")
            with open(config, "w") as fh:
                json.dump({"userID": "x", "projects": {"/a": {"history": []}}}, fh)
            self.assertTrue(cs.trust_folder(home, "/a"))
            self.assertFalse(cs.trust_folder(home, "/a"))
            with open(config) as fh:
                self.assertEqual(
                    json.load(fh), {"userID": "x", "projects": {"/a": {"history": [], "hasTrustDialogAccepted": True}}}
                )
            with open(config, "w") as fh:
                fh.write("{broken")
            with self.assertRaises(ValueError):
                cs.trust_folder(home, "/a")
            with open(config) as fh:
                self.assertEqual(fh.read(), "{broken")


class StandaloneTest(unittest.TestCase):
    def test_older_plugin_cannot_undo_it_and_newer_one_takes_over(self):
        src = os.path.join(ROOT, "py_modules")
        python = "/usr/bin/python3"
        with tempfile.TemporaryDirectory() as home:
            self.assertTrue(daemon.sync_files(src, home, python, standalone=True))
            with open(daemon.dropin_path(home)) as fh:
                dropin = fh.read()
            script = os.path.join(daemon.standalone_dir(home), "service.py")
            self.assertEqual(dropin, f"[Service]\nExecStart=\nExecStart={python} {script}\n")
            # A 0.5.2 plugin writes only the unit and the usual folder, and the
            # unit is the same as ours, so the drop-in still decides what runs.
            with open(daemon.unit_path(home)) as fh:
                self.assertEqual(
                    fh.read(), daemon.unit_text(python, os.path.join(daemon.install_dir(home), "service.py"))
                )
            # A plugin with this code removes it.
            self.assertTrue(daemon.sync_files(src, home, python))
            self.assertFalse(os.path.exists(daemon.dropin_path(home)))
            self.assertFalse(os.path.exists(daemon.standalone_dir(home)))


@unittest.skipIf(os.getuid() == 0, "the installer refuses to run as root")
class InstallScriptTest(unittest.TestCase):
    def test_installs_into_home(self):
        with tempfile.TemporaryDirectory() as home:
            fake = os.path.join(home, "fake-bin")
            os.mkdir(fake)
            for name in ("systemctl", "loginctl", "journalctl", "sleep"):
                executable(os.path.join(fake, name), f'#!/bin/sh\necho {name} "$@" >> "{home}/calls"\n')
            env = {**os.environ, "HOME": home, "PATH": fake + os.pathsep + os.environ["PATH"]}
            out = subprocess.run(
                ["bash", os.path.join(ROOT, "install-service.sh")], env=env, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            code = os.path.join(home, ".local", "share", "claude-sessions-standalone")
            self.assertTrue(os.path.exists(os.path.join(code, "service.py")))
            with open(os.path.join(home, "calls")) as fh:
                calls = fh.read()
            self.assertIn("systemctl --user enable claude-sessions.service", calls)
            self.assertIn("loginctl enable-linger", calls)


if __name__ == "__main__":
    unittest.main()
