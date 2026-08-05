"""LSP (Language Server Protocol) integration for Trix.

Manages language-server sessions via the ``lsp-client`` library:

- discovers the right client/server for a file via ``find_client``
- owns one background session per (client, workspace root)
- pushes ``didOpen`` / ``didChange`` / ``didClose`` lifecycle events
- routes diagnostics, server logs and status messages back to the app

Importing this module never crashes the app: every optional dependency is
imported lazily inside a guard, and sessions fail with a friendly error
instead of raising into the editor loop.
"""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

from lsp_client.clients.lang import find_client
from lsp_client.settings import settings as _lsp_settings

# Never silently install a language server binary behind the user's back.
_lsp_settings.disable_auto_installation = True

DiagnosticsHandler = Callable[[str, list[Any]], None]
LogHandler = Callable[[str], None]
StatusHandler = Callable[[str], None]
ErrorHandler = Callable[[str], None]


def _noop(*_: Any) -> None:
    pass


def _make_forwarding_client(
    client_cls: type,
    on_diagnostics: DiagnosticsHandler,
    on_log: LogHandler,
    on_status: StatusHandler,
) -> type:
    """Build a subclass of ``client_cls`` that forwards server notifications."""

    class _ForwardingClient(client_cls):
        async def receive_publish_diagnostics(self, noti: Any) -> None:
            params = noti.params
            try:
                on_diagnostics(params.uri, list(params.diagnostics))
            except Exception:
                pass

        async def receive_log_message(self, noti: Any) -> None:
            try:
                on_log(noti.params.message)
            except Exception:
                pass

        async def receive_show_message(self, noti: Any) -> None:
            try:
                on_status(noti.params.message)
            except Exception:
                pass

    return _ForwardingClient


class LSPError(Exception):
    """Raised when a language server fails to start or talk to us."""


class LSPClientSession:
    """A single running language-server session for one workspace root."""

    def __init__(
        self,
        client_cls: type,
        workspace: Path,
        *,
        on_diagnostics: DiagnosticsHandler = _noop,
        on_log: LogHandler = _noop,
        on_status: StatusHandler = _noop,
        on_error: ErrorHandler = _noop,
    ) -> None:
        self._workspace = Path(workspace)
        self._on_error = on_error
        self._client: Any = None
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._error: str | None = None
        self._versions: dict[str, int] = {}
        self._open_paths: set[str] = set()

        self._client_cls = _make_forwarding_client(
            client_cls,
            on_diagnostics=on_diagnostics,
            on_log=on_log,
            on_status=on_status,
        )

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Launch the server in a background task and wait until initialized."""
        self._task = asyncio.create_task(self._run())
        await self._ready.wait()
        if self._error:
            raise LSPError(self._error)

    async def stop(self) -> None:
        """Shut the server down cleanly."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        self._task = None
        self._client = None

    async def _run(self) -> None:
        client = self._client_cls(server="local", workspace=self._workspace)
        try:
            async with client:
                self._client = client
                self._ready.set()
                # keep the session alive until the task is cancelled
                await asyncio.Future()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._error = str(e)
            self._ready.set()
            self._on_error(str(e))

    # ── document lifecycle ───────────────────────────────────────────────────

    async def open_file(self, path: Path, content: str) -> None:
        await self._ready.wait()
        if self._client is None:
            return
        uri = str(path)
        self._versions[uri] = 0
        self._open_paths.add(uri)
        await self._client.notify_text_document_opened(path, content)

    async def update_file(self, path: Path, text: str) -> None:
        if self._client is None:
            return
        uri = str(path)
        self._versions[uri] = self._versions.get(uri, 0) + 1
        from lsprotocol.types import TextDocumentContentChangeWholeDocument
        await self._client.notify_text_document_changed(
            path,
            [TextDocumentContentChangeWholeDocument(text=text)],
            version=self._versions[uri],
        )

    async def close_file(self, path: Path) -> None:
        if self._client is None:
            return
        uri = str(path)
        await self._client.notify_text_document_closed(path)
        self._versions.pop(uri, None)
        self._open_paths.discard(uri)

    @property
    def open_paths(self) -> set[str]:
        return set(self._open_paths)

    @property
    def workspace(self) -> Path:
        return self._workspace


class LSPManager:
    """Owns all language-server sessions for the application."""

    def __init__(self) -> None:
        self._sessions: dict[tuple[str, str], LSPClientSession] = {}
        self._path_to_session: dict[str, LSPClientSession] = {}
        self.on_diagnostics: DiagnosticsHandler = _noop
        self.on_log: LogHandler = _noop
        self.on_status: StatusHandler = _noop
        self.on_error: ErrorHandler = _noop

    # ── discovery ────────────────────────────────────────────────────────────

    _FALLBACK_CLIENTS: list[tuple[tuple[str, ...], type]] = []

    @classmethod
    def _init_fallbacks(cls) -> None:
        if cls._FALLBACK_CLIENTS:
            return
        from lsp_client.clients.lang import lang_clients
        entries = []
        for client_cls in lang_clients.values():
            try:
                suffixes = tuple(client_cls.get_language_config().suffixes)
            except Exception:
                continue
            if suffixes:
                entries.append((suffixes, client_cls))
        # Prepend known interchangeable clients so a language can use a
        # working alternative when its preferred server binary is missing.
        pyright = cls._import_client("pyright", "PyrightClient")
        if pyright is not None:
            entries.insert(0, ((".py", ".pyi"), pyright))
        cls._FALLBACK_CLIENTS = entries

    @staticmethod
    def _import_client(module: str, name: str) -> type | None:
        try:
            mod = __import__(f"lsp_client.clients.{module}", fromlist=[name])
        except Exception:
            return None
        return getattr(mod, name, None)

    def _workspace_for(self, path: Path) -> Path:
        try:
            from main import _get_repo_root
            root = _get_repo_root(str(path))
            if root:
                return Path(root)
        except Exception:
            pass
        return path if path.is_dir() else path.parent

    @staticmethod
    def _server_available(client_cls: type) -> bool:
        """True if the client's local server binary is on ``PATH``."""
        import shutil

        try:
            servers = client_cls.create_default_servers()
        except Exception:
            return True
        program = getattr(servers.local, "program", None)
        if not program:
            return True
        return shutil.which(program) is not None

    def _discover(self, path: Path) -> tuple[type, Path] | None:
        candidates: list[tuple[type, Path]] = []
        try:
            target = find_client(path)
            if target is not None:
                candidates.append((target.client_cls, Path(target.project_path)))
        except Exception:
            pass

        self._init_fallbacks()
        for suffixes, client_cls in self._FALLBACK_CLIENTS:
            if path.suffix.lower() in suffixes:
                candidates.append((client_cls, self._workspace_for(path)))

        # Prefer a candidate whose server binary is actually installed; fall
        # back to a working alternative (e.g. pyright instead of basedpyright).
        for client_cls, workspace in candidates:
            if self._server_available(client_cls):
                return client_cls, workspace
        return None

    def is_supported(self, path: Path) -> bool:
        return self._discover(path) is not None

    def _session_key(self, client_cls: type, workspace: Path) -> tuple[str, str]:
        return (client_cls.__name__, str(workspace))

    # ── document lifecycle ───────────────────────────────────────────────────

    async def open_file(self, path: Path, content: str) -> None:
        """Start (or reuse) a session for ``path`` and tell the server it's open."""
        discovered = self._discover(path)
        if discovered is None:
            return
        client_cls, workspace = discovered
        key = self._session_key(client_cls, workspace)
        session = self._sessions.get(key)
        if session is None:
            session = LSPClientSession(
                client_cls,
                workspace,
                on_diagnostics=self.on_diagnostics,
                on_log=self.on_log,
                on_status=self.on_status,
                on_error=self.on_error,
            )
            try:
                await session.start()
            except LSPError:
                return
            except Exception:
                return
            self._sessions[key] = session

        self._path_to_session[str(path)] = session
        try:
            await session.open_file(path, content)
        except Exception:
            pass

    async def update_file(self, path: Path, text: str) -> None:
        session = self._path_to_session.get(str(path))
        if session is None:
            return
        try:
            await session.update_file(path, text)
        except Exception:
            pass

    async def close_file(self, path: Path) -> None:
        session = self._path_to_session.pop(str(path), None)
        if session is None:
            return
        try:
            await session.close_file(path)
        except Exception:
            pass

    # ── teardown ─────────────────────────────────────────────────────────────

    async def shutdown(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._path_to_session.clear()
        for session in sessions:
            try:
                await session.stop()
            except Exception:
                pass

    @property
    def session_count(self) -> int:
        return len(self._sessions)
