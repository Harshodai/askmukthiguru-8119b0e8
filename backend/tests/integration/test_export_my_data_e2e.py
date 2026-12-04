#!/usr/bin/env python3
"""Exercise export-my-data against a verified loopback Supabase stack.

Creates two synthetic Auth users, seeds more than the export page cap for one,
serves the checked-in Edge Function handler locally, and removes all synthetic state.
This intentionally refuses non-loopback API URLs and never prints credentials.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
FUNCTION = "export-my-data"
PAGE_CAP = 500
USER_A_ROWS = 503
USER_B_ROWS = 3


class SafeFailure(RuntimeError):
    """A generic failure that never includes credentials or response bodies."""


@dataclass(frozen=True)
class LocalProject:
    api_url: str
    anon_key: str
    service_role_key: str
    docker_host: str


class LocalHttp:
    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        expected: tuple[int, ...] = (200,),
    ) -> tuple[int, dict[str, str], bytes]:
        request_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with self._opener.open(req, timeout=12) as response:
                status = response.status
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                payload = response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            response_headers = {key.lower(): value for key, value in exc.headers.items()}
            payload = exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SafeFailure(f"Local HTTP request failed ({type(exc).__name__})") from None
        if status not in expected:
            raise SafeFailure(f"Local endpoint returned HTTP {status}")
        return status, response_headers, payload


def _docker_host() -> str:
    docker = shutil.which("docker") or "/Users/harshodaikolluru/.docker/bin/docker"
    try:
        context = subprocess.run(
            [docker, "context", "show"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        host = subprocess.run(
            [docker, "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        raise SafeFailure("Could not verify the selected local Docker context") from None
    if not host.startswith("unix://"):
        raise SafeFailure("Local Supabase verification requires a Unix-socket Docker context")
    return host


def _read_local_project() -> LocalProject:
    docker_host = _docker_host()
    workdir_value = os.environ.get("AMG_EXPORT_SUPABASE_WORKDIR")
    workdir = Path(workdir_value).resolve() if workdir_value else ROOT
    if workdir_value and (
        not workdir.is_relative_to(Path("/private/tmp"))
        or not workdir.name.startswith("amg-export-supabase.")
    ):
        raise SafeFailure("Refusing unexpected disposable Supabase project directory")
    expected_port = 55321 if workdir_value else 54321
    with tempfile.TemporaryDirectory(prefix="amg-export-status-") as temporary_home:
        env = os.environ.copy()
        env.update(
            {
                "HOME": temporary_home,
                "DOCKER_HOST": docker_host,
                "SUPABASE_DISABLE_TELEMETRY": "1",
            }
        )
        try:
            result = subprocess.run(
                ["supabase", "status", "-o", "env"],
                cwd=workdir,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=45,
            )
        except (subprocess.SubprocessError, OSError):
            raise SafeFailure("Supabase CLI could not read local project status") from None
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, raw_value = line.partition("=")
        if separator:
            values[key] = _unquote_status_value(raw_value.strip())
    api_url = values.get("API_URL", "")
    parsed = urllib.parse.urlsplit(api_url)
    try:
        is_loopback = bool(parsed.hostname) and ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        is_loopback = False
    if parsed.scheme != "http" or not is_loopback or parsed.port != expected_port:
        raise SafeFailure("Refusing export test: Supabase API is not the expected loopback service")
    anon_key = values.get("ANON_KEY") or values.get("PUBLISHABLE_KEY")
    service_role_key = values.get("SERVICE_ROLE_KEY") or values.get("SECRET_KEY")
    if not anon_key or not service_role_key:
        raise SafeFailure("Local Supabase did not provide both required local API keys")
    if _jwt_role(anon_key) not in {"anon", "publishable_key"}:
        raise SafeFailure("Local public key does not identify the anonymous Supabase role")
    if _jwt_role(service_role_key) not in {"service_role", "secret_key"}:
        raise SafeFailure("Local service key does not identify the service role")
    return LocalProject(api_url.rstrip("/"), anon_key, service_role_key, docker_host)


def _unquote_status_value(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _jwt_role(token: str) -> str:
    parts = token.split(".")
    if len(parts) != 3:
        return ""
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError, json.JSONDecodeError):
        return ""
    role = claims.get("role")
    return role if isinstance(role, str) else ""


def _json(payload: bytes) -> Any:
    try:
        return json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SafeFailure("Local API returned an invalid JSON response") from None


def _headers(project: LocalProject, key: str, bearer: str | None = None) -> dict[str, str]:
    return {
        "apikey": key,
        "Authorization": f"Bearer {bearer or key}",
    }


def _verify_local_services(http: LocalHttp, project: LocalProject) -> None:
    auth_url = project.api_url + "/auth/v1/health"
    status, _headers_out, payload = http.request("GET", auth_url, expected=(200,))
    auth = _json(payload)
    if status != 200 or not isinstance(auth, dict) or auth.get("name") != "GoTrue":
        raise SafeFailure("Loopback Auth identity check did not identify GoTrue")
    rest_url = project.api_url + "/rest/v1/meditation_sessions?select=id&limit=0"
    status, _headers_out, payload = http.request(
        "GET",
        rest_url,
        headers=_headers(project, project.service_role_key),
        expected=(200,),
    )
    if status != 200 or not isinstance(_json(payload), list):
        raise SafeFailure("Loopback PostgREST identity check failed")


def _admin_headers(project: LocalProject) -> dict[str, str]:
    return _headers(project, project.service_role_key)


def _create_user(
    http: LocalHttp, project: LocalProject, email: str, password: str
) -> tuple[str, str]:
    _status, _response_headers, payload = http.request(
        "POST",
        project.api_url + "/auth/v1/admin/users",
        headers=_admin_headers(project),
        body={"email": email, "password": password, "email_confirm": True},
        expected=(200, 201),
    )
    user = _json(payload)
    user_id = user.get("id") if isinstance(user, dict) else None
    try:
        normalized = str(uuid.UUID(user_id))
    except (ValueError, TypeError, AttributeError):
        raise SafeFailure("Local Auth did not create a valid synthetic identity") from None
    if user.get("email") != email:
        raise SafeFailure("Local Auth returned a different synthetic identity")
    return normalized, email


def _access_token(http: LocalHttp, project: LocalProject, email: str, password: str) -> str:
    url = project.api_url + "/auth/v1/token?grant_type=password"
    _status, _response_headers, payload = http.request(
        "POST",
        url,
        headers={"apikey": project.anon_key},
        body={"email": email, "password": password},
        expected=(200,),
    )
    response = _json(payload)
    token = response.get("access_token") if isinstance(response, dict) else None
    if not isinstance(token, str) or _jwt_role(token) != "authenticated":
        raise SafeFailure("Local Auth did not issue a signed authenticated session")
    return token


def _seed_sessions(
    http: LocalHttp,
    project: LocalProject,
    user_id: str,
    *,
    count: int,
    prefix: str,
) -> list[str]:
    ids = [str(uuid.uuid4()) for _ in range(count)]
    rows = [
        {
            "id": row_id,
            "user_id": user_id,
            "duration_seconds": index + 1,
            "breath_cycles": index % 17,
            "completed": True,
        }
        for index, row_id in enumerate(ids)
    ]
    http.request(
        "POST",
        project.api_url + "/rest/v1/meditation_sessions",
        headers={
            **_admin_headers(project),
            "Prefer": "return=minimal",
            "Content-Type": "application/json",
        },
        body=rows,
        expected=(200, 201, 204),
    )
    return ids


def _read_function(
    http: LocalHttp,
    project: LocalProject,
    endpoint: str,
    token: str,
    *,
    allow_not_ready: bool = False,
) -> tuple[int, dict[str, str], Any]:
    status, headers, payload = http.request(
        "GET",
        endpoint,
        headers={
            "apikey": project.anon_key,
            "Authorization": f"Bearer {token}",
        },
        expected=(200, 401, 404, 500, 502, 503) if allow_not_ready else (200,),
    )
    return status, headers, _json(payload)


def _wait_for_function(
    http: LocalHttp, project: LocalProject, endpoint: str, token: str, process: subprocess.Popen
) -> tuple[dict[str, str], dict[str, Any]]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SafeFailure("Local Edge Function server exited before becoming ready")
        try:
            status, headers, body = _read_function(
                http, project, endpoint, token, allow_not_ready=True
            )
        except SafeFailure:
            time.sleep(0.5)
            continue
        if status in (401, 500):
            raise SafeFailure(f"Local export handler returned HTTP {status}")
        if status == 200:
            if not isinstance(body, dict):
                raise SafeFailure("Local export function returned an invalid response")
            return headers, body
        time.sleep(0.5)
    raise SafeFailure("Local Edge Function did not become ready within 60 seconds")


def _assert_export(
    body: Any,
    headers: dict[str, str],
    *,
    user_id: str,
    email: str,
    own_session_ids: list[str],
    foreign_user_id: str,
    foreign_email: str,
    foreign_session_ids: list[str],
) -> None:
    if headers.get("cache-control", "").lower() != "private, no-store":
        raise SafeFailure("Export response is missing private no-store cache protection")
    if headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise SafeFailure("Export response did not return JSON")
    if not isinstance(body, dict) or body.get("user") != {"id": user_id, "email": email}:
        raise SafeFailure("Export response did not identify the authenticated synthetic user")
    sessions = body.get("meditation_sessions")
    if not isinstance(sessions, list):
        raise SafeFailure("Export omitted the meditation-session section")
    actual_ids = [row.get("id") for row in sessions if isinstance(row, dict)]
    if len(sessions) != len(own_session_ids) or set(actual_ids) != set(own_session_ids):
        raise SafeFailure("Export pagination omitted or duplicated synthetic rows")
    serialized = json.dumps(body, sort_keys=True)
    if foreign_user_id in serialized or foreign_email in serialized:
        raise SafeFailure("Export included another synthetic account identity")
    if any(session_id in serialized for session_id in foreign_session_ids):
        raise SafeFailure("Export included another synthetic account's session rows")


def _cleanup_user(http: LocalHttp, project: LocalProject, user_id: str) -> None:
    # Delete only rows keyed to the two UUIDs created by this run; this makes
    # teardown safe even if local Auth cascade behavior differs by migration.
    query = urllib.parse.urlencode({"user_id": f"eq.{user_id}"})
    http.request(
        "DELETE",
        project.api_url + "/rest/v1/meditation_sessions?" + query,
        headers={**_admin_headers(project), "Prefer": "return=minimal"},
        expected=(200, 204),
    )
    http.request(
        "DELETE",
        project.api_url + "/auth/v1/admin/users/" + user_id,
        headers=_admin_headers(project),
        expected=(200, 204, 404),
    )
    _status, _headers_out, payload = http.request(
        "GET",
        project.api_url
        + "/rest/v1/meditation_sessions?"
        + urllib.parse.urlencode({"select": "id", "user_id": f"eq.{user_id}"}),
        headers=_admin_headers(project),
        expected=(200,),
    )
    if _json(payload) != []:
        raise SafeFailure("Synthetic meditation rows remain after cleanup")


def run() -> None:
    project = _read_local_project()
    http = LocalHttp()
    _verify_local_services(http, project)

    run_id = uuid.uuid4().hex
    email_a = f"export-a-{run_id}@gmail.com"
    email_b = f"export-b-{run_id}@gmail.com"
    password_a = secrets.token_urlsafe(32)
    password_b = secrets.token_urlsafe(32)
    created_users: list[str] = []
    function_process: subprocess.Popen | None = None
    temporary = tempfile.TemporaryDirectory(prefix="amg-export-function-")
    work = Path(temporary.name)
    handler = ROOT / "supabase/functions" / FUNCTION / "handler.ts"
    runner = work / "serve.ts"
    runner.write_text(
        f'import {{ exportMyData }} from "{handler.as_uri()}";\n'
        "export default { fetch: exportMyData };\n",
        encoding="utf-8",
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    env = {
        "HOME": str(Path.home()),
        "SUPABASE_URL": project.api_url,
        "SUPABASE_ANON_KEY": project.anon_key,
    }
    try:
        user_a, _ = _create_user(http, project, email_a, password_a)
        created_users.append(user_a)
        user_b, _ = _create_user(http, project, email_b, password_b)
        created_users.append(user_b)
        http.request(
            "POST",
            project.api_url + "/rest/v1/user_roles",
            headers={**_admin_headers(project), "Prefer": "resolution=merge-duplicates"},
            body={"user_id": user_a, "role": "admin"},
            expected=(201, 204),
        )
        token_a = _access_token(http, project, email_a, password_a)
        token_b = _access_token(http, project, email_b, password_b)
        account_role_query = urllib.parse.urlencode({"select": "role", "user_id": f"eq.{user_b}"})
        http.request(
            "GET",
            f"{project.api_url}/rest/v1/user_roles?{account_role_query}",
            headers={"apikey": project.anon_key, "Authorization": f"Bearer {token_a}"},
            expected=(403,),
        )
        session_ids_a = _seed_sessions(http, project, user_a, count=USER_A_ROWS, prefix="a")
        session_ids_b = _seed_sessions(http, project, user_b, count=USER_B_ROWS, prefix="b")

        deno = shutil.which("deno")
        if not deno:
            raise SafeFailure("Deno is required for local export verification")
        service_host = urllib.parse.urlsplit(project.api_url).netloc
        function_process = subprocess.Popen(
            [
                deno,
                "serve",
                "--no-lock",
                "--cached-only",
                "--no-prompt",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--allow-env=SUPABASE_URL,SUPABASE_ANON_KEY,ALLOWED_ORIGINS",
                f"--allow-net={service_host},127.0.0.1:{port}",
                str(runner),
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for table in (
            "profiles",
            "conversations",
            "chat_messages",
            "meditation_sessions",
            "canonical_memories",
            "guru_memories",
        ):
            status, _, _ = http.request(
                "GET",
                f"{project.api_url}/rest/v1/{table}?select=*&limit=1",
                headers={"apikey": project.anon_key, "Authorization": f"Bearer {token_a}"},
                expected=(200, 400, 401, 403, 404, 500),
            )
            if status != 200:
                raise SafeFailure(f"Local export prerequisite {table} returned HTTP {status}")
        headers_a, body_a = _wait_for_function(http, project, endpoint, token_a, function_process)
        _assert_export(
            body_a,
            headers_a,
            user_id=user_a,
            email=email_a,
            own_session_ids=session_ids_a,
            foreign_user_id=user_b,
            foreign_email=email_b,
            foreign_session_ids=session_ids_b,
        )
        headers_b, body_b = _wait_for_function(http, project, endpoint, token_b, function_process)
        if {"role": "admin"} not in body_a.get("roles", []):
            raise SafeFailure("Export omitted the caller's own administrator role")
        if {"role": "admin"} in body_b.get("roles", []):
            raise SafeFailure("Export included another account's administrator role")
        _assert_export(
            body_b,
            headers_b,
            user_id=user_b,
            email=email_b,
            own_session_ids=session_ids_b,
            foreign_user_id=user_a,
            foreign_email=email_a,
            foreign_session_ids=session_ids_a,
        )
        print(
            "Local export E2E passed: 503-row pagination, two Auth sessions, "
            "private no-store headers, and account isolation verified."
        )
    finally:
        cleanup_errors: list[str] = []
        if function_process is not None and function_process.poll() is None:
            function_process.send_signal(signal.SIGTERM)
            try:
                function_process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                function_process.kill()
                function_process.wait()
                cleanup_errors.append("Local Edge Function server required a forced stop")
        for user_id in reversed(created_users):
            try:
                _cleanup_user(http, project, user_id)
            except SafeFailure as exc:
                cleanup_errors.append(str(exc))
        temporary.cleanup()
        if cleanup_errors:
            raise SafeFailure("Synthetic test data cleanup did not complete")


if __name__ == "__main__":
    try:
        run()
    except SafeFailure as exc:
        print(f"Local export E2E failed: {exc}")
        raise SystemExit(1)
