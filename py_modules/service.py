"""The Claude Sessions service: prompts, Remote Control and settings.

This runs as a systemd user service (see `daemon.py`), so Remote Control and
running prompts keep going when Decky Loader restarts, updates, or breaks
after a Steam update. The Decky plugin is only a front end: it talks to the
service over a Unix socket with newline-delimited JSON:

* request  `{"id": 1, "method": "list_sessions", "args": {"limit": 50}}`
* response `{"id": 1, "result": ...}` or `{"id": 1, "error": "message"}`
* event    `{"event": "claude_job", "payload": {...}}`, sent to every client

When the service can't be installed, the plugin runs `Service` in its own
process instead, as earlier versions did.

Uses only the standard library and has no `decky` import, so it runs on the
Deck's system Python and can be unit tested anywhere.
"""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Set

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import claude_sessions as cs  # noqa: E402
import remote_control as rc  # noqa: E402

Emit = Callable[[str, Dict[str, Any]], Awaitable[None]]

# Methods the plugin may call, local or over the socket.
METHODS = (
    "get_settings",
    "set_settings",
    "get_status",
    "list_sessions",
    "list_projects",
    "get_session",
    "recent_folders",
    "send_prompt",
    "get_job",
    "list_jobs",
    "stop_job",
    "list_remotes",
    "get_remote",
    "start_remote",
    "answer_remote",
    "stop_remote",
)

NO_CLI = "Claude Code CLI not found. Install it on this device or set its path in settings."

# Seconds to wait before restarting the Remote Control server, by failed attempt.
BACKOFF = (5, 15, 30, 60, 300)
STABLE_AFTER = 600  # a run this long starts the backoff over
ONLINE_HOST = "api.anthropic.com"
ONLINE_RETRY = 5
# Server folder when no default folder is set: the home folder can't be trusted.
REMOTE_FOLDER = "claude-remote"


def is_online() -> bool:
    try:
        with socket.create_connection((ONLINE_HOST, 443), timeout=5):
            return True
    except OSError:
        return False


def socket_path() -> str:
    # Not $XDG_RUNTIME_DIR: Decky's backend may carry another user's value.
    return os.environ.get("CLAUDE_SESSIONS_SOCKET") or f"/run/user/{os.getuid()}/claude-sessions.sock"


def settings_path(user_home: str) -> str:
    return os.path.join(user_home, ".config", "claude-sessions", "settings.json")


class Service:
    def __init__(self, user_home: str, settings_file: str, emit: Emit, logger=None, run_dir: str = "", online=is_online):
        self.home = user_home
        self.settings_file = settings_file
        self.emit = emit
        self.logger = logger or logging.getLogger("claude-sessions")
        self.settings: Dict[str, Any] = dict(cs.DEFAULT_SETTINGS)
        self.jobs = cs.JobManager(user_home, emit, self.logger)
        self.remotes = rc.RemoteManager(user_home, emit, self.logger)
        self.online = online
        # "on"/"off" after Start/Stop. It lives in /run, so a reboot forgets it.
        self.state_file = os.path.join(run_dir or os.path.dirname(socket_path()), "claude-sessions.remote")
        self._supervisor: Optional[asyncio.Task] = None
        self._load_settings()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        state = self._read_state()
        if state == "on" or (not state and self.settings.get("remote_boot") != "0"):
            self._supervise()

    async def stop(self) -> None:
        await self._end_supervisor()
        await self.jobs.stop_all()
        await self.remotes.stop_all()

    # ------------------------------------------------------------------ #
    # Settings
    # ------------------------------------------------------------------ #

    def _load_settings(self) -> None:
        try:
            with open(self.settings_file) as fh:
                stored = json.load(fh)
            self.settings = {**cs.DEFAULT_SETTINGS, **{k: v for k, v in stored.items() if k in cs.DEFAULT_SETTINGS}}
        except (OSError, ValueError):
            self.settings = dict(cs.DEFAULT_SETTINGS)

    def _save_settings(self) -> None:
        os.makedirs(os.path.dirname(self.settings_file), exist_ok=True)
        with open(self.settings_file, "w") as fh:
            json.dump(self.settings, fh, indent=2)

    async def get_settings(self) -> dict:
        return {**self.settings, "permission_modes": cs.PERMISSION_MODES}

    async def set_settings(self, settings: dict) -> dict:
        for key in cs.DEFAULT_SETTINGS:
            if key in settings and isinstance(settings[key], str):
                self.settings[key] = settings[key].strip()
        error = None
        if self.settings.get("default_cwd"):
            self.settings["default_cwd"] = os.path.expanduser(self.settings["default_cwd"])
            error = self._make_default_folder()
        self._save_settings()
        result = await self.get_settings()
        if error:
            result["error"] = error
        return result

    def _make_default_folder(self) -> Optional[str]:
        """Create the default folder if it's missing. Returns an error message, or None."""
        folder = self.settings.get("default_cwd") or ""
        if not folder:
            return None
        if not os.path.isabs(folder):
            return f"The default folder must be a full path, such as {self.home}/Projects."
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            return f"Couldn't create {folder}: {exc.strerror or exc}"
        return None

    # ------------------------------------------------------------------ #
    # Status
    # ------------------------------------------------------------------ #

    def _claude(self) -> Optional[str]:
        return cs.find_claude(self.home, self.settings.get("claude_path", ""))

    async def get_status(self) -> dict:
        claude = self._claude()
        version = None
        if claude:
            try:
                out = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: subprocess.run(
                        [claude, "--version"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        env=cs.subprocess_env(self.home),
                    ),
                )
                text = (out.stdout or out.stderr).strip()
                version = text.splitlines()[0] if text else None
            except Exception as exc:
                self.logger.warning("claude --version failed: %s", exc)
        return {
            "claude_path": claude,
            "version": version,
            "projects_dir": cs.projects_dir(self.home),
            "has_projects": os.path.isdir(cs.projects_dir(self.home)),
            "home": self.home,
        }

    # ------------------------------------------------------------------ #
    # Sessions
    # ------------------------------------------------------------------ #

    async def list_sessions(self, limit: int = 50, cwd: str = "") -> list:
        sessions = await asyncio.get_event_loop().run_in_executor(
            None, cs.list_sessions, self.home, int(limit), cwd or ""
        )
        remote = set(self.remotes.active_keys())
        for s in sessions:
            job = self.jobs.running_for(s["id"])
            s["running_job"] = job.id if job else None
            s["remote"] = s["id"] in remote
        return sessions

    async def list_projects(self) -> list:
        return await asyncio.get_event_loop().run_in_executor(None, cs.list_projects, self.home)

    async def get_session(self, session_id: str, max_messages: int = 200):
        session = await asyncio.get_event_loop().run_in_executor(
            None, cs.get_session, self.home, session_id, int(max_messages)
        )
        if session:
            job = self.jobs.running_for(session_id)
            session["running_job"] = job.to_dict() if job else None
        return session

    async def recent_folders(self) -> list:
        folders = await asyncio.get_event_loop().run_in_executor(None, cs.recent_cwds, self.home)
        default = self.settings.get("default_cwd") or self.home
        return [default] + [f for f in folders if f != default]

    # ------------------------------------------------------------------ #
    # Prompts
    # ------------------------------------------------------------------ #

    async def send_prompt(self, session_id: str, cwd: str, prompt: str) -> dict:
        """Continue `session_id`, or start a new session in `cwd` when it is empty."""
        prompt = (prompt or "").strip()
        if not prompt:
            return {"error": "Type a prompt first."}
        claude = self._claude()
        if not claude:
            return {"error": NO_CLI}
        if session_id:
            session = cs.get_session(self.home, session_id, 1)
            if not session:
                return {"error": "Session not found."}
            cwd = session["cwd"] or cwd
            if self.remotes.get(session_id):
                return {"error": "This session is on Remote Control. Continue it from the Claude app, or stop Remote Control first."}
        if not cwd:
            self._make_default_folder()
        cwd = cwd or self.settings.get("default_cwd") or self.home
        try:
            job = await self.jobs.start(claude, prompt, session_id or None, cwd, self.settings)
        except Exception as exc:
            self.logger.exception("send_prompt failed")
            return {"error": str(exc)}
        return {"job": job.to_dict()}

    async def get_job(self, job_id: str):
        job = self.jobs.jobs.get(job_id)
        return job.to_dict() if job else None

    async def list_jobs(self) -> list:
        return [j.to_dict() for j in self.jobs.jobs.values() if j.status == "running"]

    async def stop_job(self, job_id: str) -> bool:
        return await self.jobs.stop(job_id)

    # ------------------------------------------------------------------ #
    # Remote Control
    # ------------------------------------------------------------------ #

    def _read_state(self) -> str:
        try:
            with open(self.state_file) as fh:
                return fh.read().strip()
        except OSError:
            return ""

    def _write_state(self, state: str) -> None:
        try:
            with open(self.state_file, "w") as fh:
                fh.write(state)
        except OSError as exc:
            self.logger.warning("couldn't write %s: %s", self.state_file, exc)

    def _server_folder(self) -> str:
        folder = self.settings.get("default_cwd") or ""
        if not folder or os.path.realpath(folder) == os.path.realpath(self.home):
            folder = os.path.join(self.home, REMOTE_FOLDER)
        return folder

    async def _start_server(self) -> rc.Remote:
        claude = self._claude()
        if not claude:
            raise RuntimeError(NO_CLI)
        folder = self._server_folder()
        os.makedirs(folder, exist_ok=True)
        try:
            cs.trust_folder(self.home, folder)
        except Exception as exc:
            self.logger.warning("couldn't mark %s as trusted: %s", folder, exc)
        self.logger.info("starting the Remote Control server in %s", folder)
        return await self.remotes.start(claude, rc.SERVER, "Steam Deck", folder, self.settings)

    def _supervise(self, remote: Optional[rc.Remote] = None) -> None:
        self._supervisor = asyncio.ensure_future(self._keep_server_running(remote))

    async def _end_supervisor(self) -> None:
        task, self._supervisor = self._supervisor, None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _keep_server_running(self, remote: Optional[rc.Remote]) -> None:
        """Start the server, and start it again whenever it exits, until cancelled."""
        attempt = 0
        error = None
        while True:
            started = time.monotonic()
            try:
                if not remote:
                    await self._wait_online()
                    started = time.monotonic()
                    remote = await self._start_server()
                    await self.emit(rc.EVENT, remote.to_dict())
                await remote.done.wait()
                error = remote.error
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            remote = None
            if time.monotonic() - started >= STABLE_AFTER:
                attempt = 0
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            attempt += 1
            self.logger.warning("Remote Control server stopped, trying again in %ss: %s", delay, error or "no error")
            await self.emit(rc.EVENT, self._waiting(error))
            await asyncio.sleep(delay)

    async def _wait_online(self) -> None:
        loop = asyncio.get_event_loop()
        waiting = False
        while not await loop.run_in_executor(None, self.online):
            if not waiting:
                waiting = True
                self.logger.info("waiting for the network")
                await self.emit(rc.EVENT, self._waiting(None))
            await asyncio.sleep(ONLINE_RETRY)

    def _waiting(self, error: Optional[str]) -> Dict[str, Any]:
        """What the panel shows between two runs of the server."""
        remote = rc.Remote(rc.SERVER, "Steam Deck", self._server_folder())
        remote.status = "waiting"
        remote.error = error
        return remote.to_dict()

    async def list_remotes(self) -> list:
        return [r.to_dict() for r in self.remotes.remotes.values() if r.status != "exited"]

    async def get_remote(self, key: str):
        remote = self.remotes.remotes.get(key)
        supervised = self._supervisor and not self._supervisor.done()
        if key == rc.SERVER and supervised and not self.remotes.get(key):
            return self._waiting(remote.error if remote else None)
        return remote.to_dict() if remote else None

    async def start_remote(self, key: str) -> dict:
        """Start the Remote Control server (key "server") or put one session on Remote Control."""
        claude = self._claude()
        if not claude:
            return {"error": NO_CLI}
        if key == rc.SERVER:
            self._write_state("on")
            running = self.remotes.get(key)
            if running and self._supervisor and not self._supervisor.done():
                return {"remote": running.to_dict()}
            await self._end_supervisor()
            try:
                remote = await self._start_server()
            except Exception as exc:
                self.logger.exception("start_remote failed")
                self._supervise()
                return {"error": str(exc)}
            self._supervise(remote)
            return {"remote": remote.to_dict()}
        session = cs.get_session(self.home, key, 1)
        if not session:
            return {"error": "Session not found."}
        if self.jobs.running_for(key):
            return {"error": "Wait for the current prompt to finish first."}
        name = (session["title"] or "Steam Deck session")[:60]
        cwd = session["cwd"] or self.home
        try:
            remote = await self.remotes.start(claude, key, name, cwd, self.settings)
        except Exception as exc:
            self.logger.exception("start_remote failed")
            return {"error": str(exc)}
        return {"remote": remote.to_dict()}

    async def answer_remote(self, key: str, text: str) -> bool:
        return await self.remotes.answer(key, text)

    async def stop_remote(self, key: str) -> bool:
        if key == rc.SERVER:
            self._write_state("off")
            waiting = self._supervisor is not None
            await self._end_supervisor()
            return await self.remotes.stop(key) or waiting
        return await self.remotes.stop(key)

    # ------------------------------------------------------------------ #
    # Dispatch
    # ------------------------------------------------------------------ #

    async def call(self, method: str, args: Any = None) -> Any:
        """Run one of METHODS with positional (list) or keyword (dict) arguments."""
        if method not in METHODS:
            raise ValueError(f"Unknown method: {method}")
        if isinstance(args, dict):
            return await getattr(self, method)(**args)
        return await getattr(self, method)(*(args or []))


# --------------------------------------------------------------------------- #
# Socket server
# --------------------------------------------------------------------------- #


class Server:
    """Serves a `Service` on a Unix socket and broadcasts its events."""

    def __init__(self, path: str):
        self.path = path
        self.service: Optional[Service] = None
        self.clients: Set[asyncio.StreamWriter] = set()
        self._server: Optional[asyncio.AbstractServer] = None

    async def broadcast(self, event: str, payload: Dict[str, Any]) -> None:
        line = (json.dumps({"event": event, "payload": payload}) + "\n").encode()
        for writer in list(self.clients):
            try:
                writer.write(line)
                await writer.drain()
            except Exception:
                self.clients.discard(writer)

    async def start(self, service: Service) -> None:
        self.service = service
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self._server = await asyncio.start_unix_server(self._client, path=self.path, limit=16 * 1024 * 1024)
        os.chmod(self.path, 0o600)

    async def close(self) -> None:
        if self._server:
            self._server.close()
        for writer in list(self.clients):
            writer.close()
        if self._server:
            # Since Python 3.12 this waits for every client to be closed.
            await self._server.wait_closed()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                asyncio.ensure_future(self._handle(line, writer))
        except Exception:
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    async def _handle(self, line: bytes, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(line)
            req_id = request.get("id")
        except ValueError:
            return
        try:
            assert self.service
            reply = {"id": req_id, "result": await self.service.call(request.get("method", ""), request.get("args"))}
        except Exception as exc:
            reply = {"id": req_id, "error": str(exc) or type(exc).__name__}
        try:
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        except Exception:
            self.clients.discard(writer)


# --------------------------------------------------------------------------- #
# Client (used by the Decky plugin)
# --------------------------------------------------------------------------- #


class Client:
    """Calls the service over its socket and passes its events to `on_event`."""

    def __init__(self, path: str, on_event: Emit, logger=None):
        self.path = path
        self.on_event = on_event
        self.logger = logger
        self._writer: Optional[asyncio.StreamWriter] = None
        self._reader_task: Optional[asyncio.Future] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def connect(self, attempts: int = 1, delay: float = 0.5) -> bool:
        async with self._lock:
            for attempt in range(attempts):
                if self._writer:
                    return True
                try:
                    reader, writer = await asyncio.open_unix_connection(self.path, limit=16 * 1024 * 1024)
                except OSError:
                    if attempt + 1 < attempts:
                        await asyncio.sleep(delay)
                    continue
                self._writer = writer
                self._reader_task = asyncio.ensure_future(self._read(reader))
                return True
            return False

    async def _read(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "event" in msg:
                    try:
                        await self.on_event(msg["event"], msg.get("payload") or {})
                    except Exception:
                        if self.logger:
                            self.logger.exception("event handler failed")
                    continue
                future = self._pending.pop(msg.get("id"), None)
                if future and not future.done():
                    if "error" in msg:
                        future.set_exception(RuntimeError(msg["error"]))
                    else:
                        future.set_result(msg.get("result"))
        except Exception:
            pass
        finally:
            self._drop()

    def _drop(self) -> None:
        if self._writer:
            self._writer.close()
        self._writer = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError("The Claude Sessions service stopped. Try again."))
        self._pending.clear()

    async def call(self, method: str, args: Any = None, timeout: float = 60) -> Any:
        if not await self.connect(attempts=6):
            raise RuntimeError("The Claude Sessions service isn't running.")
        self._next_id += 1
        req_id = self._next_id
        future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = future
        assert self._writer
        self._writer.write((json.dumps({"id": req_id, "method": method, "args": args or []}) + "\n").encode())
        await self._writer.drain()
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(req_id, None)

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        self._drop()


# --------------------------------------------------------------------------- #
# Entry point (systemd)
# --------------------------------------------------------------------------- #


async def run(path: str, user_home: str, settings_file: str) -> None:
    logger = logging.getLogger("claude-sessions")
    server = Server(path)
    service = Service(user_home, settings_file, server.broadcast, logger)
    await server.start(service)
    logger.info("Claude Sessions service listening on %s", path)
    await service.start()

    stopping = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    await stopping.wait()
    logger.info("stopping")
    await service.stop()
    await server.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    home = os.path.expanduser("~")
    asyncio.run(run(socket_path(), home, settings_path(home)))


if __name__ == "__main__":
    main()
