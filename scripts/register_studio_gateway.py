#!/usr/bin/env python3
"""Register the loopback Unsloth Remote MCP gateway in Unsloth Studio (P7-4b).

The helper loads the same validated settings and secrets as the application
(``config.yaml``, environment overrides, ``secrets/secrets.env``) and manages one
Studio external MCP server row:

* ``--register`` (default): create when absent, update when the Authorization
  header or ``is_enabled`` differs, no-op when already correct;
* ``--status``: list the matching server id/url/enabled state;
* ``--remove``: delete every matching server row;
* ``--refresh``: after registering, call Studio's probe endpoint with an 8 s
  timeout and print only the discovered tool count/names (a failure is a warning,
  because registration has already succeeded).

Secrets are never printed, logged or placed in a URL: the Studio API key travels
only in the request ``Authorization`` header and the gateway token only inside the
MCP server's ``headers`` field. Studio response bodies are never printed either.

Usage (from the repository root, with the project virtual environment)::

    .venv/Scripts/python.exe scripts/register_studio_gateway.py --register
    .venv/bin/python scripts/register_studio_gateway.py --status

Exit codes: ``0`` success, ``1`` Studio/network/HTTP failure, ``2`` configuration
or argument error.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final, TextIO
from urllib.parse import quote

import httpx

from unsloth_remote.config import (
    CONFIG_INVALID,
    CONFIG_SECRET_MISSING,
    SECRET_GATEWAY_TOKEN,
    SECRET_STUDIO_API_KEY,
    ConfigError,
    Settings,
    load_settings,
)
from unsloth_remote.security.secrets import SecretFileProvider

__all__ = [
    "API_TIMEOUT",
    "DISPLAY_NAME",
    "EXIT_CONFIG",
    "EXIT_OK",
    "EXIT_STUDIO_FAILURE",
    "GATEWAY_URL_HOST",
    "GATEWAY_URL_PATH",
    "REFRESH_TIMEOUT",
    "StudioMcpClient",
    "StudioRequestError",
    "main",
    "run_cli",
]

#: Studio external MCP server display name owned by this addon.
DISPLAY_NAME: Final[str] = "Unsloth Remote"

#: Literal loopback host and path of the upstream gateway (docs/MCP_TOOLS.md §3.1).
GATEWAY_URL_HOST: Final[str] = "127.0.0.1"
GATEWAY_URL_PATH: Final[str] = "/mcp"

#: Exit codes (task P7-4b): 0 success, 1 Studio/network/HTTP failure, 2 config.
EXIT_OK: Final[int] = 0
EXIT_STUDIO_FAILURE: Final[int] = 1
EXIT_CONFIG: Final[int] = 2

#: Explicit timeouts for management calls and for the 8 s refresh probe.
API_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
REFRESH_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(8.0)

#: Studio statuses that are safe to retry for idempotent requests only.
_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({502, 503, 504})

_TIMEOUT_MESSAGE: Final[str] = "Studio request timed out (timeout)."
_NETWORK_MESSAGE: Final[str] = "Studio request failed (network_error)."


class StudioRequestError(Exception):
    """A safe, value-free Studio/network/HTTP failure.

    Inputs: ``message`` must be a fixed sentence containing neither a secret nor a
    response body; ``status_code`` is the HTTP status when one was received.

    Failure modes: none. The message is rendered by the CLI as-is.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _http_failure_message(status: int) -> str:
    """Map an HTTP status to a value-free sentence (never the response body)."""
    if status == 400:
        return "Studio rejected the request (HTTP 400)."
    if status == 401:
        return "Studio rejected the API key (HTTP 401). Check UNSLOTH_REMOTE_STUDIO_API_KEY."
    if status == 403:
        return "Studio refused this request (HTTP 403)."
    if status == 404:
        return "Studio reported the server or route as not found (HTTP 404)."
    if status == 409:
        return "Studio reported a conflict (HTTP 409)."
    if status >= 500:
        return f"Studio returned a server error (HTTP {status})."
    return f"Studio returned HTTP {status}."


def gateway_url_for(settings: Settings) -> str:
    """Build the literal loopback gateway URL from the validated gateway port."""
    return f"http://{GATEWAY_URL_HOST}:{settings.gateway.port}{GATEWAY_URL_PATH}"


def _server_path(server_id: str) -> str:
    """Encode a Studio server id into its route path (no path traversal)."""
    return f"/api/mcp/servers/{quote(server_id, safe='')}"


class StudioMcpClient:
    """Small synchronous Studio client for the ``/api/mcp/servers`` routes.

    Inputs: validated Studio base URL, the owner API key (only ever placed in the
    ``Authorization`` header), an optional ``httpx`` transport for offline tests
    and a bounded retry budget.

    Failure modes: every transport/HTTP failure is raised as
    :class:`StudioRequestError` with a fixed sentence; response bodies and request
    headers are never included.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 1,
    ) -> None:
        self._max_retries: int = max(0, max_retries)
        self._client: httpx.Client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
            timeout=API_TIMEOUT,
            transport=transport,
            # The Studio target is loopback; never let a proxy see the bearer key.
            trust_env=False,
            follow_redirects=False,
        )

    def __enter__(self) -> StudioMcpClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool (idempotent)."""
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
        idempotent: bool = True,
    ) -> httpx.Response:
        """Send one request with bounded, status-aware retries.

        Retries only idempotent requests on timeout/transport errors and 502/503/504
        responses. Non-idempotent requests (create, refresh) are attempted once so a
        lost response can never create a duplicate server.
        """
        attempts = 1 + (self._max_retries if idempotent else 0)
        last_error: StudioRequestError | None = None
        for attempt in range(attempts):
            try:
                response = self._client.request(
                    method,
                    path,
                    json=json_body,
                    timeout=timeout,
                )
            except httpx.TimeoutException:
                last_error = StudioRequestError(_TIMEOUT_MESSAGE)
                continue
            except httpx.HTTPError:
                last_error = StudioRequestError(_NETWORK_MESSAGE)
                continue

            if response.status_code in _RETRYABLE_STATUSES and attempt + 1 < attempts:
                response.close()
                last_error = StudioRequestError(
                    _http_failure_message(response.status_code),
                    status_code=response.status_code,
                )
                continue
            if response.status_code >= 400:
                response.close()
                raise StudioRequestError(
                    _http_failure_message(response.status_code),
                    status_code=response.status_code,
                )
            return response
        if last_error is None:  # pragma: no cover - attempts >= 1 always sets one
            last_error = StudioRequestError(_NETWORK_MESSAGE)
        raise last_error

    @staticmethod
    def _parse_json(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise StudioRequestError(
                "Studio returned a malformed response (invalid JSON).",
                status_code=response.status_code,
            ) from exc

    def list_servers(self) -> list[dict[str, Any]]:
        """Return the normalized Studio external MCP server rows."""
        response = self._request("GET", "/api/mcp/servers/", idempotent=True)
        data = self._parse_json(response)
        if not isinstance(data, list):
            raise StudioRequestError("Studio returned an unexpected server list.")
        servers: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            server_id = item.get("id")
            if not isinstance(server_id, str) or not server_id:
                continue
            headers = item.get("headers")
            servers.append(
                {
                    "id": server_id,
                    "display_name": item.get("display_name")
                    if isinstance(item.get("display_name"), str)
                    else "",
                    "url": item.get("url") if isinstance(item.get("url"), str) else "",
                    "headers": headers if isinstance(headers, dict) else {},
                    "is_enabled": item.get("is_enabled", True),
                }
            )
        return servers

    def create_server(self, payload: Mapping[str, Any]) -> str:
        """Create one server row (no retry) and return its id."""
        response = self._request(
            "POST",
            "/api/mcp/servers/",
            json_body=payload,
            idempotent=False,
        )
        data = self._parse_json(response)
        server_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(server_id, str) or not server_id:
            raise StudioRequestError("Studio returned an invalid create response.")
        return server_id

    def update_server(self, server_id: str, payload: Mapping[str, Any]) -> None:
        """Apply a partial update to one server row (idempotent)."""
        self._request(
            "PUT",
            _server_path(server_id),
            json_body=payload,
            idempotent=True,
        )

    def delete_server(self, server_id: str) -> None:
        """Delete one server row; a 404 is treated as already removed."""
        try:
            self._request("DELETE", _server_path(server_id), idempotent=True)
        except StudioRequestError as exc:
            if exc.status_code == 404:
                return
            raise

    def refresh_server(self, server_id: str) -> dict[str, Any]:
        """Probe/discover tools with Studio's 8 s budget (single attempt)."""
        response = self._request(
            "POST",
            f"{_server_path(server_id)}/refresh",
            timeout=REFRESH_TIMEOUT,
            idempotent=False,
        )
        data = self._parse_json(response)
        if not isinstance(data, dict):
            raise StudioRequestError("Studio returned an unexpected refresh response.")
        tool_count = data.get("tool_count")
        return {
            "ok": data.get("ok") is True,
            "tool_count": tool_count if isinstance(tool_count, int) else None,
        }

    def list_tool_names(self, server_id: str) -> list[str] | None:
        """Return cached model-visible tool names, or ``None`` when unavailable."""
        try:
            response = self._request(
                "GET",
                f"{_server_path(server_id)}/tools",
                idempotent=True,
            )
        except StudioRequestError:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        if not isinstance(data, list):
            return None
        names: list[str] = []
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
        return names


def _load_settings(env: Mapping[str, str] | None) -> Settings:
    """Load settings through the same secret-file provider seam as ``Runtime``."""
    snapshot: Mapping[str, str] = dict(os.environ) if env is None else dict(env)
    provider = SecretFileProvider.from_environment(snapshot)
    return load_settings(env=snapshot, secret_provider=provider)


def _required_secrets(settings: Settings) -> tuple[str, str]:
    """Return the Studio API key and gateway token, or raise a value-free ConfigError."""
    api_key = settings.studio.api_key
    if api_key is None:
        raise ConfigError(
            CONFIG_SECRET_MISSING,
            field=SECRET_STUDIO_API_KEY,
            message="required secret is not set",
        )
    gateway_token = settings.gateway.token
    if gateway_token is None:
        raise ConfigError(
            CONFIG_SECRET_MISSING,
            field=SECRET_GATEWAY_TOKEN,
            message="required secret is not set",
        )
    if not settings.gateway.enabled:
        raise ConfigError(
            CONFIG_INVALID,
            field="gateway.enabled",
            message="gateway is disabled; enable it before registering it in Studio",
        )
    return api_key.get_secret_value(), gateway_token.get_secret_value()


def _matching_servers(client: StudioMcpClient, gateway_url: str) -> list[dict[str, Any]]:
    """Filter Studio's servers by our display name and exact loopback URL."""
    return [
        server
        for server in client.list_servers()
        if server.get("display_name") == DISPLAY_NAME and server.get("url") == gateway_url
    ]


def _safe_bool(value: object) -> str:
    return "true" if value is True else "false"


def _do_status(client: StudioMcpClient, gateway_url: str, out: TextIO) -> int:
    matches = _matching_servers(client, gateway_url)
    if not matches:
        print(f"not registered url={gateway_url}", file=out)
        return EXIT_OK
    for server in matches:
        print(
            f"server_id={server['id']} url={server['url']} "
            f"enabled={_safe_bool(server.get('is_enabled'))}",
            file=out,
        )
    return EXIT_OK


def _do_remove(client: StudioMcpClient, gateway_url: str, out: TextIO) -> int:
    matches = _matching_servers(client, gateway_url)
    if not matches:
        print(f"not registered url={gateway_url}", file=out)
        return EXIT_OK
    for server in matches:
        server_id = str(server["id"])
        client.delete_server(server_id)
        print(f"removed server_id={server_id}", file=out)
    return EXIT_OK


def _do_refresh(client: StudioMcpClient, server_id: str, out: TextIO, err: TextIO) -> None:
    """Probe the registered gateway; any failure is a warning, never a crash."""
    try:
        result = client.refresh_server(server_id)
    except StudioRequestError as exc:
        print(
            f"warning: refresh failed: {exc.message} Registration is still in place.",
            file=err,
        )
        return
    if not result["ok"]:
        print(
            "warning: refresh failed: Studio could not discover the gateway tools; "
            "they stay unavailable during Studio's 60 s cool-off. Registration is still in place.",
            file=err,
        )
        return
    names = client.list_tool_names(server_id)
    count = result["tool_count"]
    if count is None:
        count = len(names) if names is not None else 0
    if names:
        print(f"refresh ok tool_count={count} tools={', '.join(names)}", file=out)
    else:
        print(f"refresh ok tool_count={count} tools=none", file=out)


def _do_register(
    client: StudioMcpClient,
    gateway_url: str,
    gateway_token: str,
    out: TextIO,
    err: TextIO,
    *,
    refresh: bool,
) -> int:
    matches = _matching_servers(client, gateway_url)
    desired_headers = {"Authorization": f"Bearer {gateway_token}"}

    if not matches:
        payload = {
            "display_name": DISPLAY_NAME,
            "url": gateway_url,
            "headers": desired_headers,
            "is_enabled": True,
        }
        server_id = client.create_server(payload)
        print(f"created server_id={server_id} enabled=true", file=out)
    else:
        if len(matches) > 1:
            ids = ", ".join(str(item["id"]) for item in matches)
            print(
                f"warning: multiple matching Studio servers ({ids}); updating the first.",
                file=err,
            )
        existing = matches[0]
        server_id = str(existing["id"])
        update: dict[str, Any] = {}
        if existing.get("headers") != desired_headers:
            update["headers"] = desired_headers
        if existing.get("is_enabled", True) is not True:
            update["is_enabled"] = True
        if update:
            client.update_server(server_id, update)
            print(f"updated server_id={server_id} enabled=true", file=out)
        else:
            print(f"unchanged server_id={server_id} enabled=true", file=out)

    if refresh:
        _do_refresh(client, server_id, out, err)
    return EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="register_studio_gateway.py",
        description=(
            "Register, inspect or remove the loopback Unsloth Remote MCP gateway as an "
            "external MCP server in Unsloth Studio. Settings and secrets are loaded from "
            "config.yaml, the environment and secrets/secrets.env exactly like the app."
        ),
        epilog=(
            "Exit codes: 0 success, 1 Studio/network/HTTP failure, 2 configuration or "
            "argument error. No secret (Studio API key, gateway token) is ever printed."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--register",
        action="store_true",
        help=(
            "Create or update the Studio server entry (default when no mode is given). "
            "Idempotent: unchanged entries are left untouched."
        ),
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Show matching Studio server id, URL and enabled state (never headers).",
    )
    mode.add_argument(
        "--remove",
        action="store_true",
        help="Delete every matching Studio server entry (idempotent).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "After --register, ask Studio to probe the gateway (8 s timeout) and print "
            "only the discovered tool count/names. A failure is a warning."
        ),
    )
    return parser


def _silence_http_loggers() -> None:
    """Keep httpx/httpcore from ever formatting request headers into logs."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run the helper with injected arguments, environment and HTTP transport.

    Inputs: ``argv`` (defaults to ``sys.argv[1:]``), optional ``env`` snapshot,
    optional ``httpx`` transport (tests supply ``MockTransport``), and output
    streams (defaults to ``sys.stdout``/``sys.stderr``).

    Outputs: the process exit code ``0``/``1``/``2``.

    Failure modes: configuration problems return ``2`` with only the error code and
    field; Studio/network/HTTP failures return ``1`` with a fixed sentence; invalid
    arguments exit through argparse with code ``2``. No secret or response body is
    written to any stream.
    """
    stdout: TextIO = sys.stdout if out is None else out
    stderr: TextIO = sys.stderr if err is None else err
    parser = _build_parser()
    args = parser.parse_args(list(sys.argv[1:]) if argv is None else list(argv))
    if args.refresh and (args.status or args.remove):
        parser.error("--refresh can only be used with --register")

    _silence_http_loggers()

    try:
        settings = _load_settings(env)
        api_key, gateway_token = _required_secrets(settings)
    except ConfigError as exc:
        print(f"register-studio-gateway: {exc.code} ({exc.field})", file=stderr)
        return EXIT_CONFIG

    gateway_url = gateway_url_for(settings)
    try:
        with StudioMcpClient(
            settings.studio.base_url,
            api_key,
            transport=transport,
            max_retries=settings.studio.max_retries,
        ) as client:
            if args.status:
                return _do_status(client, gateway_url, stdout)
            if args.remove:
                return _do_remove(client, gateway_url, stdout)
            return _do_register(
                client,
                gateway_url,
                gateway_token,
                stdout,
                stderr,
                refresh=args.refresh,
            )
    except StudioRequestError as exc:
        print(f"register-studio-gateway: {exc.message}", file=stderr)
        return EXIT_STUDIO_FAILURE
    except Exception as exc:  # noqa: BLE001 - never leak a traceback or a secret
        print(
            f"register-studio-gateway: internal error ({type(exc).__name__})",
            file=stderr,
        )
        return EXIT_STUDIO_FAILURE


def main() -> int:
    """Console entry point: parse ``sys.argv`` and return the exit code."""
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
