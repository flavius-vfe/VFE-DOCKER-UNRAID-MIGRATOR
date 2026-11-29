#!/usr/bin/env python3
"""Unraid Bidirectional Container Migrator.

A dependency-light, two-agent migration service for moving one Docker container
between two Unraid servers on a trusted LAN. Each server runs the same image.
The agents pair through a one-time code, inspect local Docker metadata through
its Unix socket, transfer persistent data with a temporary authenticated rsync
daemon, recreate the container on the destination, and retain the source for
rollback unless the user explicitly chooses otherwise.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.dom import minidom

APP_NAME = "VFE Docker Backup & Migration Manager"
APP_VERSION = "0.0.6-beta.1"
# The CI-built beta image sets this environment variable; stable defaults are unchanged.
APP_VERSION = os.getenv("VFE_BUILD_VERSION", APP_VERSION)
MIGRATION_PROTOCOL_VERSION = 8
HEALTH_TIMEOUT = max(10, int(os.getenv("HEALTH_TIMEOUT", "120")))
HEALTH_STABLE_SECONDS = max(3, int(os.getenv("HEALTH_STABLE_SECONDS", "15")))
BIND_ADDRESS = os.getenv("BIND_ADDRESS", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", os.getenv("PORT", "8240")))
RSYNC_PORT = int(os.getenv("RSYNC_PORT", "8241"))
DOCKER_HOST = os.getenv("DOCKER_HOST", "unix:///var/run/docker.sock")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
WEB_DIR = Path(__file__).resolve().parent / "web"
HOST_PREFIX = Path(os.getenv("HOST_PREFIX", "/host"))
APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
SESSION_HOURS = max(1, int(os.getenv("SESSION_HOURS", "12")))
STOP_TIMEOUT = max(1, int(os.getenv("STOP_TIMEOUT", "30")))
PAIR_CODE_MINUTES = max(2, int(os.getenv("PAIR_CODE_MINUTES", "10")))
PEER_TIMEOUT = max(5, int(os.getenv("PEER_TIMEOUT", "30")))
TRANSFER_TIMEOUT = max(60, int(os.getenv("TRANSFER_TIMEOUT", "3600")))
IMAGE_PULL_TIMEOUT = max(60, int(os.getenv("IMAGE_PULL_TIMEOUT", "900")))
ALLOWED_HOST_ROOTS = tuple(
    p.rstrip("/") or "/"
    for p in os.getenv("ALLOWED_HOST_ROOTS", "/mnt,/var/lib/docker/volumes").split(",")
    if p.strip()
)
TEMPLATE_HOST_DIR = "/boot/config/plugins/dockerMan/templates-user"
STATE_FILE = DATA_DIR / "state.json"
SESSION_KEY_FILE = DATA_DIR / "session.key"
JOBS_DIR = DATA_DIR / "jobs"
TMP_DIR = DATA_DIR / "tmp"
RSYNC_DIR = DATA_DIR / "rsync"
SELF_CONTAINER_ID = os.getenv("HOSTNAME", "")

LOG = logging.getLogger("unraid-migrator")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)

STATE_LOCK = threading.RLock()
JOBS_LOCK = threading.RLock()
RSYNC_LOCK = threading.RLock()
NONCE_LOCK = threading.Lock()
LOGIN_LOCK = threading.Lock()
RECENT_NONCES: dict[str, float] = {}
LOGIN_FAILURES: dict[str, dict[str, float]] = {}
ACTIVE_RSYNC: dict[str, Any] = {}
JOB_THREADS: dict[str, threading.Thread] = {}
IMAGE_TASKS_LOCK = threading.RLock()
IMAGE_TASKS: dict[str, dict[str, Any]] = {}
MIGRATION_START_LOCK = threading.RLock()

CONTAINER_ID_RE = re.compile(r"^[A-Fa-f0-9]{12,64}$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
RSYNC_PROGRESS_RE = re.compile(r"\s*([0-9,]+)\s+(\d{1,3})%")
IMAGE_ID_RE = re.compile(r"^sha256:[A-Fa-f0-9]{64}$")


def normalize_pull_reference(image: str) -> str:
    """Normalize a Docker image reference to exactly one pull target.

    POST /images/create interprets an omitted tag as an all-tags pull. Docker's
    CLI normally defaults an untagged name to :latest before calling the API,
    so this service must do the same explicitly. Registry-port colons are not
    tags because only the final path component is considered.
    """
    reference = image.strip()
    if not reference:
        raise AppError("Image name is required", 400)
    if any(character.isspace() for character in reference):
        raise AppError("Image references cannot contain whitespace", 400)
    if "://" in reference:
        raise AppError("Docker image references must not include a URL scheme", 400)
    if IMAGE_ID_RE.fullmatch(reference):
        raise AppError(
            "The source container uses only an image ID. Choose Transfer source image instead of Pull from registry.",
            409,
        )
    if "@" in reference:
        repository, digest = reference.rsplit("@", 1)
        if not repository or not digest:
            raise AppError("Invalid Docker image digest reference", 400)
        return reference
    final_component = reference.rsplit("/", 1)[-1]
    if ":" in final_component:
        return reference
    return f"{reference}:latest"


def image_repository(image: str) -> str:
    """Return a registry repository without a tag or digest.

    Registry ports are preserved because only a colon in the final path
    component is treated as a tag separator.
    """
    reference = str(image or "").strip()
    if not reference:
        raise AppError("Source image is required", 400)
    if IMAGE_ID_RE.fullmatch(reference):
        raise AppError(
            "The source container uses only an image ID. Choose Transfer exact source image.",
            409,
        )
    if any(character.isspace() for character in reference) or "://" in reference:
        raise AppError("Source image is not a valid Docker image reference", 400)
    reference = reference.split("@", 1)[0]
    prefix, separator, final = reference.rpartition("/")
    if not separator:
        prefix = ""
    if ":" in final:
        final = final.rsplit(":", 1)[0]
    repository = f"{prefix}/{final}" if prefix else final
    if not repository:
        raise AppError("Could not determine the source image repository", 400)
    return repository


def image_has_explicit_version(image: str) -> bool:
    reference = str(image or "").strip()
    if not reference:
        return False
    if IMAGE_ID_RE.fullmatch(reference):
        return True
    if "@" in reference:
        return True
    return ":" in reference.rsplit("/", 1)[-1]


def validate_explicit_image_reference(image: str, *, field: str = "Image") -> str:
    reference = str(image or "").strip()
    if not reference:
        raise AppError(f"{field} is required", 400)
    if any(character.isspace() for character in reference) or "://" in reference:
        raise AppError(f"{field} is not a valid Docker image reference", 400)
    if not image_has_explicit_version(reference):
        raise AppError(f"{field} must include an explicit tag or digest, for example repository/image:tag", 409)
    return reference


def destination_image_reference(plan: dict[str, Any]) -> str:
    mode = str(plan.get("image_mode") or "pull_source")
    source = str(plan.get("source_image") or plan.get("image") or "").strip()
    if mode == "pull_source":
        return validate_explicit_image_reference(source, field="Source image")
    if mode == "pull_configured":
        # Docker has no distinct untagged registry object. An untagged source
        # reference is therefore normalized to exactly one safe target: latest.
        return normalize_pull_reference(source)
    if mode == "pull_latest":
        return f"{image_repository(source)}:latest"
    if mode == "pull_stable":
        return f"{image_repository(source)}:stable"
    if mode == "pull_custom":
        return validate_explicit_image_reference(str(plan.get("custom_image") or ""), field="Custom registry image")
    if mode == "existing":
        existing = str(plan.get("existing_image") or plan.get("destination_image") or "").strip()
        if not existing:
            raise AppError("Select or enter an image already present on the destination", 409)
        return existing
    if mode == "transfer":
        return source
    raise AppError("Unsupported image handling mode", 400)


def container_image_reference(plan: dict[str, Any]) -> str:
    return str(plan.get("resolved_image") or plan.get("destination_image") or plan.get("image") or "").strip()


def template_image_reference(plan: dict[str, Any]) -> str:
    return str(plan.get("destination_image") or plan.get("source_image") or plan.get("image") or "").strip()


class AppError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class DockerError(AppError):
    pass


class PeerError(AppError):
    pass


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: int = 30):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class DockerClient:
    def __init__(self, host: str = DOCKER_HOST):
        parsed = urllib.parse.urlparse(host)
        if parsed.scheme == "unix":
            self.kind = "unix"
            self.socket_path = parsed.path
        elif parsed.scheme in {"tcp", "http"}:
            self.kind = "tcp"
            self.hostname = parsed.hostname or "127.0.0.1"
            self.port = parsed.port or 2375
        else:
            raise DockerError(f"Unsupported DOCKER_HOST scheme: {parsed.scheme!r}", 500)

    def _connection(self, timeout: int = 30) -> http.client.HTTPConnection:
        if self.kind == "unix":
            return UnixHTTPConnection(self.socket_path, timeout=timeout)
        return http.client.HTTPConnection(self.hostname, self.port, timeout=timeout)

    @staticmethod
    def _error(status: int, payload: bytes) -> DockerError:
        text = payload.decode("utf-8", "replace")[:1000]
        try:
            message = json.loads(text).get("message", text)
        except json.JSONDecodeError:
            message = text
        return DockerError(message or f"Docker API HTTP {status}", status)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = self._connection(timeout)
        request_headers = {"Host": "localhost"}
        if headers:
            request_headers.update(headers)
        if body is not None:
            request_headers.setdefault("Content-Length", str(len(body)))
        elif method in {"POST", "PUT", "DELETE"}:
            request_headers.setdefault("Content-Length", "0")
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            payload = response.read()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            return response.status, response_headers, payload
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(str(exc), 503) from exc
        finally:
            connection.close()

    def json_request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        *,
        timeout: int = 30,
        accepted: tuple[int, ...] = (200, 201, 204),
    ) -> Any:
        body = None
        headers: dict[str, str] = {}
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, _, response = self.request(method, path, body=body, headers=headers, timeout=timeout)
        if status not in accepted:
            raise self._error(status, response)
        if not response:
            return None
        try:
            return json.loads(response.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise DockerError("Docker returned invalid JSON", 502) from exc

    def version(self) -> dict[str, Any]:
        return self.json_request("GET", "/version")

    def containers(self) -> list[dict[str, Any]]:
        return self.json_request("GET", "/containers/json?all=1")

    def images(self) -> list[dict[str, Any]]:
        return self.json_request("GET", "/images/json?all=0")

    def containers_with_label(self, key: str, value: str) -> list[dict[str, Any]]:
        result = []
        for container in self.containers():
            labels = container.get("Labels") or {}
            if str(labels.get(key) or "") == value:
                result.append(container)
        return result

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(container_id, safe="")
        return self.json_request("GET", f"/containers/{quoted}/json")

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        quoted = urllib.parse.quote(image, safe="")
        status, _, body = self.request("GET", f"/images/{quoted}/json")
        if status == 404:
            return None
        if status >= 400:
            raise self._error(status, body)
        return json.loads(body.decode("utf-8"))

    def remove_image_if_unused(self, image: str, expected_image_id: str = "") -> dict[str, Any]:
        """Remove an exact image only when no container references it.

        The expected ID prevents a cleanup request from deleting a newer image that
        was assigned the same tag after the migration job started.
        """
        target = self.inspect_image(expected_image_id or image)
        if target is None:
            return {"removed": False, "reason": "not-found"}
        image_id = str(target.get("Id") or "")
        if expected_image_id and image_id != expected_image_id:
            return {"removed": False, "reason": "image-changed", "image_id": image_id}

        for container in self.containers():
            if str(container.get("ImageID") or "") == image_id:
                names = [str(name).lstrip("/") for name in (container.get("Names") or [])]
                return {
                    "removed": False,
                    "reason": "in-use",
                    "image_id": image_id,
                    "containers": names,
                }

        quoted = urllib.parse.quote(image_id, safe="")
        status, _, body = self.request("DELETE", f"/images/{quoted}?force=0&noprune=0")
        if status == 404:
            return {"removed": False, "reason": "not-found", "image_id": image_id}
        if status == 409:
            return {"removed": False, "reason": "in-use", "image_id": image_id}
        if status >= 400:
            raise self._error(status, body)
        return {"removed": True, "image_id": image_id}

    def inspect_network(self, network: str) -> dict[str, Any] | None:
        quoted = urllib.parse.quote(network, safe="")
        status, _, body = self.request("GET", f"/networks/{quoted}")
        if status == 404:
            return None
        if status >= 400:
            raise self._error(status, body)
        return json.loads(body.decode("utf-8"))

    def inspect_volume(self, volume: str) -> dict[str, Any] | None:
        quoted = urllib.parse.quote(volume, safe="")
        status, _, body = self.request("GET", f"/volumes/{quoted}")
        if status == 404:
            return None
        if status >= 400:
            raise self._error(status, body)
        return json.loads(body.decode("utf-8"))

    def create_volume(self, name: str, labels: dict[str, str] | None = None) -> dict[str, Any]:
        return self.json_request(
            "POST",
            "/volumes/create",
            {"Name": name, "Labels": labels or {"com.unraid.migrator.managed": "true"}},
            accepted=(201,),
        )

    def remove_volume(self, name: str) -> bool:
        quoted = urllib.parse.quote(name, safe="")
        status, _, body = self.request("DELETE", f"/volumes/{quoted}?force=0")
        if status == 404:
            return False
        if status != 204:
            raise self._error(status, body)
        return True

    def create_network(self, config: dict[str, Any]) -> dict[str, Any]:
        return self.json_request("POST", "/networks/create", config, accepted=(201,))

    def pull_image(self, image: str, log_callback=None, timeout: int = IMAGE_PULL_TIMEOUT) -> str:
        pull_reference = normalize_pull_reference(image)
        if log_callback and pull_reference != image.strip():
            log_callback(f"Image: Untagged reference resolved to {pull_reference}; pulling one tag only")
        quoted = urllib.parse.quote(pull_reference, safe="")
        connection = self._connection(timeout=timeout)
        try:
            connection.request("POST", f"/images/create?fromImage={quoted}", headers={"Host": "localhost", "Content-Length": "0"})
            response = connection.getresponse()
            if response.status >= 400:
                raise self._error(response.status, response.read())
            while True:
                line = response.readline()
                if not line:
                    break
                if log_callback:
                    try:
                        event = json.loads(line.decode("utf-8"))
                        text = event.get("status") or event.get("error") or "Pulling image"
                        detail = event.get("progress") or event.get("id") or ""
                        log_callback(f"Image: {text} {detail}".strip())
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(str(exc), 503) from exc
        finally:
            connection.close()
        return pull_reference

    def save_image(self, image: str, destination: Path, progress_callback=None) -> None:
        quoted = urllib.parse.quote(image, safe="")
        connection = self._connection(timeout=TRANSFER_TIMEOUT)
        try:
            connection.request("GET", f"/images/{quoted}/get", headers={"Host": "localhost"})
            response = connection.getresponse()
            if response.status >= 400:
                raise self._error(response.status, response.read())
            written = 0
            with destination.open("wb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written += len(chunk)
                    if progress_callback:
                        progress_callback(written)
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(str(exc), 503) from exc
        finally:
            connection.close()

    def load_image(self, source: Path, log_callback=None) -> None:
        size = source.stat().st_size
        connection = self._connection(timeout=TRANSFER_TIMEOUT)
        try:
            connection.putrequest("POST", "/images/load?quiet=0")
            connection.putheader("Host", "localhost")
            connection.putheader("Content-Type", "application/x-tar")
            connection.putheader("Content-Length", str(size))
            connection.endheaders()
            with source.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    connection.send(chunk)
            response = connection.getresponse()
            if response.status >= 400:
                raise self._error(response.status, response.read())
            for raw in response:
                if log_callback:
                    try:
                        event = json.loads(raw.decode("utf-8"))
                        text = event.get("stream") or event.get("error")
                        if text:
                            log_callback(f"Image load: {text.strip()}")
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(str(exc), 503) from exc
        finally:
            connection.close()

    def stop_container(self, container_id: str) -> None:
        quoted = urllib.parse.quote(container_id, safe="")
        status, _, body = self.request("POST", f"/containers/{quoted}/stop?t={STOP_TIMEOUT}")
        if status not in {204, 304}:
            raise self._error(status, body)

    def start_container(self, container_id: str) -> None:
        quoted = urllib.parse.quote(container_id, safe="")
        status, _, body = self.request("POST", f"/containers/{quoted}/start")
        if status not in {204, 304}:
            raise self._error(status, body)

    def rename_container(self, container_id: str, name: str) -> None:
        quoted = urllib.parse.quote(container_id, safe="")
        target = urllib.parse.quote(name, safe="")
        self.json_request("POST", f"/containers/{quoted}/rename?name={target}")

    def set_restart_policy(self, container_id: str, policy: dict[str, Any]) -> None:
        quoted = urllib.parse.quote(container_id, safe="")
        self.json_request("POST", f"/containers/{quoted}/update", {"RestartPolicy": policy})

    def remove_container(self, container_id: str) -> None:
        quoted = urllib.parse.quote(container_id, safe="")
        status, _, body = self.request("DELETE", f"/containers/{quoted}?v=0&force=0")
        if status not in {204, 404}:
            raise self._error(status, body)

    def create_container(self, name: str, payload: dict[str, Any]) -> str:
        quoted = urllib.parse.quote(name, safe="")
        result = self.json_request("POST", f"/containers/create?name={quoted}", payload, accepted=(201,))
        return str(result["Id"])


# ---------- persistent state ----------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_name(value: str, fallback: str = "item") -> str:
    cleaned = SAFE_NAME_RE.sub("-", value.strip()).strip("-.")
    return cleaned[:120] or fallback


def validate_ipv4(value: str, *, field: str = "LAN IP") -> str:
    value = value.strip()
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise AppError(f"{field} must be a valid IPv4 address", 400) from exc
    if address.version != 4:
        raise AppError(f"{field} must be an IPv4 address in this release", 400)
    return str(address)


def validate_port(value: Any, *, field: str) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError(f"{field} must be a number", 400) from exc
    if not 1 <= port <= 65535:
        raise AppError(f"{field} must be between 1 and 65535", 400)
    return port


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def default_state() -> dict[str, Any]:
    return {
        "server_id": str(uuid.uuid4()),
        "server_name": socket.gethostname(),
        "lan_ip": "",
        "web_port": WEB_PORT,
        "rsync_port": RSYNC_PORT,
        "peers": {},
        "pair_code": None,
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }


def load_state() -> dict[str, Any]:
    with STATE_LOCK:
        if not STATE_FILE.exists():
            state = default_state()
            atomic_write_json(STATE_FILE, state)
            return state
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            backup = STATE_FILE.with_suffix(f".corrupt-{int(time.time())}.json")
            try:
                STATE_FILE.replace(backup)
            except OSError:
                pass
            state = default_state()
            atomic_write_json(STATE_FILE, state)
        state.setdefault("peers", {})
        state.setdefault("web_port", WEB_PORT)
        state.setdefault("rsync_port", RSYNC_PORT)
        return state


def save_state(state: dict[str, Any]) -> None:
    with STATE_LOCK:
        state["updated_at"] = utc_now()
        atomic_write_json(STATE_FILE, state)


def public_server_info(state: dict[str, Any] | None = None) -> dict[str, Any]:
    state = state or load_state()
    return {
        "server_id": state["server_id"],
        "server_name": state.get("server_name", "Unraid Server"),
        "lan_ip": state.get("lan_ip", ""),
        "web_port": int(state.get("web_port", WEB_PORT)),
        "rsync_port": int(state.get("rsync_port", RSYNC_PORT)),
        "version": APP_VERSION,
    }


def session_secret() -> bytes:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not SESSION_KEY_FILE.exists():
        SESSION_KEY_FILE.write_text(secrets.token_hex(32), encoding="ascii")
        os.chmod(SESSION_KEY_FILE, 0o600)
    return SESSION_KEY_FILE.read_text(encoding="ascii").strip().encode("ascii")


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * ((4 - len(value) % 4) % 4))


def create_session() -> tuple[str, str]:
    csrf = secrets.token_urlsafe(24)
    payload = {
        "user": APP_USERNAME,
        "exp": int(time.time()) + SESSION_HOURS * 3600,
        "csrf": csrf,
    }
    encoded = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = b64url_encode(hmac.new(session_secret(), encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{signature}", csrf


def verify_session(token: str) -> dict[str, Any] | None:
    try:
        encoded, signature = token.split(".", 1)
        expected = b64url_encode(hmac.new(session_secret(), encoded.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        payload = json.loads(b64url_decode(encoded).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if payload.get("user") != APP_USERNAME:
            return None
        return payload
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def cookie_value(header: str | None, name: str) -> str:
    if not header:
        return ""
    jar = cookies.SimpleCookie()
    try:
        jar.load(header)
        morsel = jar.get(name)
        return morsel.value if morsel else ""
    except cookies.CookieError:
        return ""


# ---------- peer protocol ----------


def normalize_peer_url(value: str) -> str:
    value = value.strip().rstrip("/")
    if not value.startswith(("http://", "https://")):
        value = "http://" + value
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise PeerError("Enter a valid peer URL, for example http://192.168.0.102:8240")
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))


def peer_signature(secret: str, method: str, path: str, timestamp: str, nonce: str, body_hash: str) -> str:
    canonical = "\n".join((method.upper(), path, timestamp, nonce, body_hash)).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def peer_headers(peer_id: str, secret: str, method: str, path: str, body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(16)
    body_hash = hashlib.sha256(body).hexdigest()
    return {
        "X-Migrator-Peer": peer_id,
        "X-Migrator-Timestamp": timestamp,
        "X-Migrator-Nonce": nonce,
        "X-Migrator-Content-SHA256": body_hash,
        "X-Migrator-Signature": peer_signature(secret, method, path, timestamp, nonce, body_hash),
    }


def http_json(
    url: str,
    method: str = "GET",
    payload: Any | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = PEER_TIMEOUT,
) -> Any:
    parsed = urllib.parse.urlparse(url)
    connection_class = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_class(parsed.hostname, parsed.port, timeout=timeout)
    body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
    request_headers["Content-Length"] = str(len(body))
    if headers:
        request_headers.update(headers)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    try:
        connection.request(method, path, body=body if body else None, headers=request_headers)
        response = connection.getresponse()
        data = response.read()
        if response.status >= 400:
            try:
                message = json.loads(data.decode("utf-8")).get("error", data.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                message = data.decode("utf-8", "replace")
            raise PeerError(message or f"Peer returned HTTP {response.status}", response.status)
        if not data:
            return None
        return json.loads(data.decode("utf-8"))
    except socket.timeout as exc:
        raise PeerError(f"Peer request timed out after {timeout} seconds while calling {path}", 504) from exc
    except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
        if isinstance(exc, PeerError):
            raise
        raise PeerError(f"Peer connection failed while calling {path}: {exc}", 502) from exc
    finally:
        connection.close()


def get_peer(peer_id: str) -> dict[str, Any]:
    state = load_state()
    peer = state.get("peers", {}).get(peer_id)
    if not peer:
        raise PeerError("Unknown paired server", 404)
    return peer


def signed_peer_json(peer_id: str, path: str, method: str = "GET", payload: Any | None = None, timeout: int = PEER_TIMEOUT) -> Any:
    peer = get_peer(peer_id)
    body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = peer_headers(load_state()["server_id"], peer["secret"], method, path, body)
    url = peer["url"].rstrip("/") + path
    return http_json(url, method, payload, headers=headers, timeout=timeout)


def verify_peer_request(handler: BaseHTTPRequestHandler, body: bytes, path: str) -> dict[str, Any]:
    peer_id = handler.headers.get("X-Migrator-Peer", "")
    timestamp = handler.headers.get("X-Migrator-Timestamp", "")
    nonce = handler.headers.get("X-Migrator-Nonce", "")
    body_hash = handler.headers.get("X-Migrator-Content-SHA256", "")
    signature = handler.headers.get("X-Migrator-Signature", "")
    peer = get_peer(peer_id)
    try:
        timestamp_value = int(timestamp)
    except ValueError as exc:
        raise PeerError("Invalid peer timestamp", 401) from exc
    if abs(int(time.time()) - timestamp_value) > 300:
        raise PeerError("Peer request expired", 401)
    actual_hash = hashlib.sha256(body).hexdigest()
    if not hmac.compare_digest(actual_hash, body_hash):
        raise PeerError("Peer request body hash mismatch", 401)
    expected = peer_signature(peer["secret"], handler.command, path, timestamp, nonce, body_hash)
    if not hmac.compare_digest(expected, signature):
        raise PeerError("Invalid peer signature", 401)
    now = time.time()
    replay_key = f"{peer_id}:{nonce}"
    with NONCE_LOCK:
        for key, expiry in list(RECENT_NONCES.items()):
            if expiry < now:
                RECENT_NONCES.pop(key, None)
        if replay_key in RECENT_NONCES:
            raise PeerError("Replayed peer request", 401)
        RECENT_NONCES[replay_key] = now + 600
    return peer


def generate_pair_code() -> dict[str, Any]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{code}".encode("utf-8")).hexdigest()
    expires = int(time.time()) + PAIR_CODE_MINUTES * 60
    state = load_state()
    state["pair_code"] = {"salt": salt, "digest": digest, "expires": expires, "attempts": 0}
    save_state(state)
    return {"code": code, "expires": expires}


def consume_pair_code(code: str) -> None:
    with STATE_LOCK:
        _consume_pair_code_locked(code)


def _consume_pair_code_locked(code: str) -> None:
    state = load_state()
    record = state.get("pair_code")
    if not record or int(record.get("expires", 0)) < int(time.time()):
        raise PeerError("Pairing code expired or not generated", 401)
    digest = hashlib.sha256(f"{record['salt']}:{code}".encode("utf-8")).hexdigest()
    if not hmac.compare_digest(digest, record.get("digest", "")):
        record["attempts"] = int(record.get("attempts", 0)) + 1
        if record["attempts"] >= 10:
            state["pair_code"] = None
        else:
            state["pair_code"] = record
        save_state(state)
        raise PeerError("Invalid pairing code", 401)
    state["pair_code"] = None
    save_state(state)


# ---------- host paths and Docker analysis ----------


def host_path_allowed(path: str) -> bool:
    normalized = os.path.normpath(path)
    if not normalized.startswith("/"):
        return False
    for root in ALLOWED_HOST_ROOTS:
        root_norm = os.path.normpath(root)
        if normalized == root_norm or normalized.startswith(root_norm.rstrip("/") + "/"):
            return True
    return False


def validate_host_path(path: str) -> str:
    if any(ord(character) < 32 for character in path):
        raise AppError("Host paths cannot contain control characters", 400)
    normalized = os.path.normpath(path.strip())
    if not host_path_allowed(normalized):
        raise AppError(
            f"Host path {path!r} is outside allowed roots: {', '.join(ALLOWED_HOST_ROOTS)}",
            400,
        )
    if normalized in {"/", "/mnt", "/var", "/var/lib", "/var/lib/docker", "/var/lib/docker/volumes"}:
        raise AppError("Refusing to migrate a broad system path", 400)
    return normalized


def host_to_local(path: str) -> Path:
    normalized = validate_host_path(path)
    local = HOST_PREFIX / normalized.lstrip("/")
    current = HOST_PREFIX
    if current.is_symlink():
        raise AppError("Host mount prefix cannot be a symlink", 409)
    for part in Path(normalized).parts[1:]:
        current = current / part
        if current.is_symlink():
            raise AppError(f"Symlinked host path is not supported: {normalized}", 409)
    resolved = local.resolve()
    if not any(resolved.is_relative_to((HOST_PREFIX / root.lstrip("/")).resolve())
               for root in ALLOWED_HOST_ROOTS):
        raise AppError("Resolved host path escaped allowed roots", 409)
    parts = Path(normalized).parts
    if len(parts) <= 3 and len(parts) > 1 and parts[1] == "mnt":
        raise AppError("Refusing to migrate a whole Unraid disk or storage root", 409)
    if any(part in {"vfe-docker-unraid-migrator", "vfe-docker-unraid-migrator-beta", "vfe-docker-unraid-migrator-v003-beta", "vfe-docker-unraid-manager", "vfe-docker-unraid-manager-dev"} for part in parts) or any(part.startswith(".vfe-migration-") for part in parts):
        raise AppError("Refusing to migrate protected agent data", 409)
    if len(parts) == 4 and parts[1] == "mnt" and parts[-1] == "appdata":
        raise AppError("Refusing to migrate the entire appdata share", 409)
    return local


def local_to_host(path: Path) -> str:
    resolved = path.resolve()
    prefix = HOST_PREFIX.resolve()
    if prefix not in resolved.parents and resolved != prefix:
        raise AppError("Path is outside the mounted host root", 400)
    return "/" + str(resolved.relative_to(prefix))


def path_size(path: Path, timeout: int = 20) -> int | None:
    if not path.exists():
        return None
    try:
        result = subprocess.run(
            ["du", "-sb", "--apparent-size", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
        return int(result.stdout.split()[0])
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def find_saved_template(container_name: str) -> tuple[str | None, str | None]:
    template_dir = HOST_PREFIX / TEMPLATE_HOST_DIR.lstrip("/")
    if not template_dir.is_dir():
        return None, None
    for path in template_dir.glob("*.xml"):
        try:
            root = ET.parse(path).getroot()
            if (root.findtext("Name") or "").strip().lower() == container_name.lower():
                return path.name, path.read_text(encoding="utf-8")
        except (ET.ParseError, OSError, UnicodeDecodeError):
            continue
    return None, None


def is_self_container(container_id: str) -> bool:
    return bool(SELF_CONTAINER_ID and container_id and container_id.startswith(SELF_CONTAINER_ID))


def container_summary(item: dict[str, Any]) -> dict[str, Any]:
    names = item.get("Names") or []
    name = names[0].lstrip("/") if names else item.get("Id", "")[:12]
    return {
        "id": item.get("Id", ""),
        "name": name,
        "image": item.get("Image", ""),
        "state": item.get("State", ""),
        "status": item.get("Status", ""),
        "created": item.get("Created"),
    }


def image_summaries() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in DockerClient().images():
        image_id = str(item.get("Id") or "")
        tags = [str(tag) for tag in (item.get("RepoTags") or []) if tag and tag != "<none>:<none>"]
        digests = [str(digest) for digest in (item.get("RepoDigests") or []) if digest and digest != "<none>@<none>"]
        references = tags or digests or [image_id]
        for reference in references:
            result.append({
                "reference": reference,
                "image_id": image_id,
                "short_id": image_id.replace("sha256:", "")[:12],
                "created": item.get("Created"),
                "size": item.get("Size"),
                "tags": tags,
                "digests": digests,
            })
    result.sort(key=lambda item: (str(item.get("reference") or "").lower(), str(item.get("image_id") or "")))
    return result


def find_container_by_name(name: str) -> dict[str, Any] | None:
    normalized = str(name or "").strip().lower()
    if not normalized:
        return None
    for item in DockerClient().containers():
        if container_summary(item)["name"].lower() == normalized:
            return item
    return None


def volume_container_users(volume_name: str) -> list[dict[str, str]]:
    users: list[dict[str, str]] = []
    client = DockerClient()
    for item in client.containers():
        container_id = str(item.get("Id") or "")
        try:
            inspect = client.inspect_container(container_id)
        except DockerError:
            continue
        for mount in inspect.get("Mounts") or []:
            if mount.get("Type") == "volume" and str(mount.get("Name") or "") == volume_name:
                users.append({"id": container_id, "name": container_summary(item)["name"]})
                break
    return users


def apply_destination_container_policy(plan: dict[str, Any]) -> str:
    destination_name = str(plan.get("destination_name") or "").strip()
    existing = find_container_by_name(destination_name) if destination_name else None
    if not existing:
        return ""
    if str(plan.get("destination_name_policy") or "error") != "replace" or not plan.get("destination_name_replace_confirmed"):
        raise AppError(f"Destination container name {destination_name} is already in use", 409)
    client = DockerClient()
    container_id = str(existing.get("Id") or "")
    inspect = client.inspect_container(container_id)
    if bool((inspect.get("State") or {}).get("Running")):
        client.stop_container(container_id)
    client.remove_container(container_id)
    return container_id


def network_blueprint(client: DockerClient, inspect: dict[str, Any]) -> dict[str, Any]:
    host = inspect.get("HostConfig") or {}
    mode = str(host.get("NetworkMode") or "bridge")
    networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    selected = networks.get(mode) or (next(iter(networks.values())) if len(networks) == 1 else {})
    blueprint: dict[str, Any] = {
        "mode": mode,
        "ipv4_address": selected.get("IPAddress") or ((selected.get("IPAMConfig") or {}).get("IPv4Address") if selected else "") or "",
        "aliases": selected.get("Aliases") or [],
        "network": None,
    }
    if mode not in {"bridge", "host", "none", "default"} and not mode.startswith("container:"):
        try:
            network = client.inspect_network(mode)
        except DockerError:
            network = None
        if network:
            blueprint["network"] = {
                "Name": network.get("Name"),
                "Driver": network.get("Driver"),
                "Internal": bool(network.get("Internal")),
                "Attachable": bool(network.get("Attachable")),
                "Ingress": bool(network.get("Ingress")),
                "IPAM": network.get("IPAM") or {},
                "Options": network.get("Options") or {},
                "Labels": network.get("Labels") or {},
            }
    return blueprint


def analyze_container(container_id: str, include_sizes: bool = True) -> dict[str, Any]:
    if not CONTAINER_ID_RE.match(container_id):
        raise AppError("Invalid container ID", 400)
    if is_self_container(container_id):
        raise AppError("The migration agent cannot migrate itself", 409)
    client = DockerClient()
    inspect = client.inspect_container(container_id)
    name = (inspect.get("Name") or "").lstrip("/") or container_id[:12]
    config = inspect.get("Config") or {}
    host = inspect.get("HostConfig") or {}
    mounts: list[dict[str, Any]] = []
    for index, mount in enumerate(inspect.get("Mounts") or []):
        mount_type = mount.get("Type")
        source = str(mount.get("Source") or "")
        target = str(mount.get("Destination") or "")
        item: dict[str, Any] = {
            "id": f"mount-{index}",
            "type": mount_type,
            "source": source,
            "target": target,
            "rw": bool(mount.get("RW", True)),
            "mode": mount.get("Mode") or ("rw" if mount.get("RW", True) else "ro"),
            "propagation": mount.get("Propagation") or "",
            "selected": mount_type in {"bind", "volume"},
            "supported": mount_type in {"bind", "volume"},
        }
        if mount_type == "volume":
            item["volume_name"] = mount.get("Name") or Path(source).parent.name
            item["destination_volume"] = item["volume_name"]
            item["destination_path"] = source
        else:
            item["destination_path"] = source
        if mount_type == "bind" and source == "/var/run/docker.sock":
            item.update(runtime_dependency=True, selected=False, supported=True, exists=True, size_bytes=0)
        elif item["supported"] and host_path_allowed(source):
            local = host_to_local(source)
            item["exists"] = local.exists()
            item["is_file"] = local.is_file()
            item["size_bytes"] = path_size(local) if include_sizes else None
        else:
            item["exists"] = False
            item["size_bytes"] = None
            if mount_type == "bind":
                item["supported"] = False
        mounts.append(item)

    ports: list[dict[str, Any]] = []
    for target, bindings in sorted((host.get("PortBindings") or {}).items()):
        container_port, _, protocol = target.partition("/")
        for binding in bindings or []:
            ports.append(
                {
                    "target": container_port,
                    "protocol": protocol or "tcp",
                    "host_ip": binding.get("HostIp") or "",
                    "source_host_port": binding.get("HostPort") or "",
                    "destination_host_port": binding.get("HostPort") or "",
                }
            )

    devices = []
    for device in host.get("Devices") or []:
        path_on_host = device.get("PathOnHost") or ""
        devices.append(
            {
                "source": path_on_host,
                "target": device.get("PathInContainer") or path_on_host,
                "permissions": device.get("CgroupPermissions") or "rwm",
                "selected": True,
                "destination_exists": (HOST_PREFIX / path_on_host.lstrip("/")).exists() if path_on_host else False,
            }
        )

    template_name, template_xml = find_saved_template(name)
    return {
        "container": {
            "id": inspect.get("Id"),
            "name": name,
            "image": config.get("Image") or inspect.get("Image"),
            "image_id": inspect.get("Image") or "",
            "state": (inspect.get("State") or {}).get("Status"),
            "running": bool((inspect.get("State") or {}).get("Running")),
            "health": ((inspect.get("State") or {}).get("Health") or {}).get("Status"),
        },
        "mounts": mounts,
        "ports": ports,
        "network": network_blueprint(client, inspect),
        "devices": devices,
        "restart_policy": host.get("RestartPolicy") or {},
        "privileged": bool(host.get("Privileged")),
        "template": {"name": template_name, "xml": template_xml},
        "inspect": inspect,
    }


# ---------- destination preflight and recreation ----------


def published_ports_in_use(exclude_container_id: str | None = None) -> set[tuple[str, str, str]]:
    result: set[tuple[str, str, str]] = set()
    client = DockerClient()
    for item in client.containers():
        if exclude_container_id and item.get("Id") == exclude_container_id:
            continue
        # Stopped containers do not hold host ports. Counting them here creates
        # false conflicts and prevents safe migrations.
        if str(item.get("State") or "").lower() != "running":
            continue
        inspect = client.inspect_container(item["Id"])
        for target, bindings in ((inspect.get("HostConfig") or {}).get("PortBindings") or {}).items():
            _, _, protocol = target.partition("/")
            for binding in bindings or []:
                port = str(binding.get("HostPort") or "")
                ip = str(binding.get("HostIp") or "")
                if port:
                    result.add((ip, port, protocol or "tcp"))
    return result


def container_name_exists(name: str) -> bool:
    return find_container_by_name(name) is not None


def next_available_port(used: set[tuple[str, str, str]], requested: set[tuple[str, str, str]], protocol: str, host_ip: str, start: int) -> int | None:
    for candidate in range(max(1024, start + 1), 65536):
        conflict = any(
            existing_port == str(candidate)
            and existing_protocol == protocol
            and (
                existing_ip == host_ip
                or existing_ip in {"", "0.0.0.0", "::"}
                or host_ip in {"", "0.0.0.0", "::"}
            )
            for existing_ip, existing_port, existing_protocol in used | requested
        )
        if not conflict:
            return candidate
    return None


def conflict(code: str, message: str, *, context: dict[str, Any] | None = None, actions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "context": context or {},
        "actions": actions or [],
    }


def assert_no_nested_mounts(local: Path) -> None:
    # Bind mounts can share a device ID, so ismount()/st_dev alone is insufficient.
    if not Path("/proc/self/mountinfo").exists():
        return
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
        if mount != local and mount.is_relative_to(local):
            raise AppError(f"Nested filesystem mount under {local}; refusing storage mutation", 409)


def clear_destination_path(destination: str, *, is_file: bool = False) -> None:
    destination = validate_host_path(destination)
    local = host_to_local(destination)
    assert_no_nested_mounts(local)
    if local.is_symlink():
        local.unlink()
    elif local.exists() and local.is_file():
        local.unlink()
    elif local.exists() and local.is_dir():
        for child in local.iterdir():
            if child.is_symlink() or child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child)
    if is_file:
        local.parent.mkdir(parents=True, exist_ok=True)
    else:
        local.mkdir(parents=True, exist_ok=True)


def runtime_socket(mapping):
    return mapping.get("type") == "bind" and mapping.get("source") == "/var/run/docker.sock"


def check_runtime_socket(mapping):
    if not runtime_socket(mapping) or mapping.get("destination_path") != "/var/run/docker.sock" or not mapping.get("runtime_confirmed"):
        raise AppError("Docker socket requires explicit approval and the original socket path", 409)
    if not stat.S_ISSOCK(Path("/var/run/docker.sock").stat().st_mode):
        raise AppError("Destination Docker socket is unavailable", 409)


def storage_groups(plan):
    groups = {}
    for mapping in plan.get("mounts") or []:
        if not mapping.get("selected", True) or runtime_socket(mapping):
            continue
        key = (mapping.get("type"), mapping.get("destination_volume") if mapping.get("type") == "volume" else mapping.get("destination_path"))
        group = groups.setdefault(key, [])
        if group:
            first = group[0]
            for field in ("source", "is_file", "existing_policy", "destructive_confirmed"):
                default = "error" if field == "existing_policy" else False if field in {"is_file", "destructive_confirmed"} else None
                if field in {"existing_policy", "destructive_confirmed"} and mapping.get("existing_policy", "error") == "error" and not mapping.get("destructive_confirmed"):
                    continue
                if first.get(field, default) != mapping.get(field, default):
                    raise AppError(f"Conflicting mappings for {key[1]}: source and storage policy must match", 409)
        group.append(mapping)
    unique=list(groups.values())
    # Collapse only matching directory ancestry on BOTH hosts. Keep every
    # Docker mount, but snapshot and synchronize the outer directory once.
    roots=[]
    for group in sorted(unique,key=lambda g:len(Path(str(g[0].get("destination_path") or "")).parts)):
        child=group[0]
        parent=None
        if child.get("type")=="bind":
            dst=Path(validate_host_path(str(child["destination_path"])))
            for candidate in roots:
                outer=candidate[0]
                if outer.get("type")!="bind":
                    continue
                base=Path(validate_host_path(str(outer["destination_path"])))
                if dst==base or not dst.is_relative_to(base):
                    continue
                if not child.get("source") or not outer.get("source") or outer.get("is_file"):
                    raise AppError("Nested bind mappings require a source directory",409)
                src=Path(validate_host_path(str(child["source"])))
                src_base=Path(validate_host_path(str(outer["source"])))
                if src!=src_base/dst.relative_to(base):
                    raise AppError("Nested destination paths must preserve the same source relative path",409)
                for member in group:
                    policy=member.get("existing_policy","error")
                    if policy!="error" and (policy!=outer.get("existing_policy","error") or bool(member.get("destructive_confirmed"))!=bool(outer.get("destructive_confirmed"))):
                        raise AppError("Nested mappings require one consistent storage policy on the parent",409)
                if outer.get("existing_policy")=="skip":
                    raise AppError("Nested bind parent cannot skip transfer",409)
                parent=candidate
                break
        if parent is None:
            roots.append(group)
        else:
            parent.extend(group)
    return roots


def agent_inspect(inspect):
    image = str((inspect.get("Config") or {}).get("Image") or "")
    repository = image.split("@")[0].rsplit(":", 1)[0]
    return repository.lower() == "ghcr.io/flavius-vfe/vfe-docker-unraid-migrator" and any(m.get("Destination") == "/data" for m in inspect.get("Mounts") or [])


def registry_image_status(reference):
    reference = validate_explicit_image_reference(reference)
    if reference.startswith("-"):
        raise AppError("Invalid image reference", 400)
    try:
        result = subprocess.run(["docker", "manifest", "inspect", reference], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "unreachable", "reference": reference}
    if result.returncode == 0:
        return {"status": "available", "reference": reference}
    error = result.stderr.lower()
    status = "authentication" if any(x in error for x in ("unauthorized", "denied", "authentication", "forbidden")) else "missing" if any(x in error for x in ("manifest unknown", "no such manifest", "not found")) else "unreachable"
    return {"status": status, "reference": reference}


def check_images_on_servers(payload):
    local_id = load_state()["server_id"]
    source_id = str(payload.get("source_server_id") or "")
    destination_id = str(payload.get("destination_server_id") or "")
    errors = []
    try:
        source = source_image_status(payload) if source_id == local_id else signed_peer_json(source_id, "/peer/image/source-check", "POST", {"container_id": payload["container_id"]}, timeout=20)
    except (AppError, OSError) as exc:
        name = get_peer(source_id).get("server_name", source_id) if source_id != local_id else "local server"
        errors.append(f"Source {name}: {exc}" + ("; force-update this agent to the latest 0.0.6-beta.1 build" if getattr(exc, "status", None) == 404 else ""))
        # Existing signed analysis and image inventory endpoints can verify older peers.
        try:
            analysis = get_server_analysis(source_id, str(payload["container_id"]))
            container = analysis["container"]
            image_id = container.get("image_id", "")
            inventory = get_server_images(source_id)["images"]
            match = next((x for x in inventory if image_id and x.get("image_id") == image_id), None)
            source = {"status": "local" if match else "missing", "reference": container.get("image", ""), "image_id": image_id, "size": match.get("size") if match else None}
        except (AppError, OSError, KeyError) as fallback:
            source = {"status": "unreachable", "reference": str(payload.get("source_image") or ""), "image_id": ""}
            errors.append(f"Source inventory check failed: {fallback}")
    request = {**payload, "source_image": source["reference"], "source_image_id": source["image_id"]}
    try:
        result = image_availability(request) if destination_id == local_id else signed_peer_json(destination_id, "/peer/image/check", "POST", request, timeout=90)
    except (AppError, OSError) as exc:
        name = get_peer(destination_id).get("server_name", destination_id) if destination_id != local_id else "local server"
        errors.append(f"Destination {name}: {exc}" + ("; force-update this agent to the latest 0.0.6-beta.1 build" if getattr(exc, "status", None) == 404 else ""))
        result = {mode: {"status": "unreachable"} for mode in ("pull_configured", "pull_latest", "pull_stable", "pull_source", "pull_custom", "existing")}
        try:
            inventory = get_server_images(destination_id)["images"]
            image_id = source["image_id"]
            match = next((x for x in inventory if image_id and x.get("image_id") == image_id), None)
            result["matching_destination"] = {"status": "local" if match else "missing", "reference": image_id}
            for mode in ("pull_configured", "pull_latest", "pull_stable", "pull_source", "pull_custom", "existing"):
                try:
                    ref = destination_image_reference({**request, "image_mode": mode})
                    found = next((x for x in inventory if ref in (x.get("reference"), x.get("image_id"))), None)
                    result[mode] = {"status": "local" if found else ("missing" if mode == "existing" else "unreachable"), "reference": ref}
                except AppError:
                    result[mode] = {"status": "invalid"}
        except (AppError, OSError, KeyError) as fallback:
            errors.append(f"Destination inventory check failed: {fallback}")
    result["transfer"] = source
    result["errors"] = errors
    return result


def source_image_status(payload):
    client = DockerClient()
    container = client.inspect_container(str(payload["container_id"]))
    image_id = str(container.get("Image") or "")
    info = client.inspect_image(image_id) if IMAGE_ID_RE.fullmatch(image_id) else None
    return {"status": "local" if info else "missing", "reference": str((container.get("Config") or {}).get("Image") or image_id), "image_id": image_id, "size": info.get("Size") if info else None}


def image_availability(payload):
    client = DockerClient()
    source = str(payload.get("source_image") or "")
    modes = payload.get("modes") or ["pull_configured", "pull_latest", "pull_stable", "pull_source"]
    result = {}
    checked = {}
    for mode in modes:
        if mode not in {"pull_configured", "pull_latest", "pull_stable", "pull_source", "pull_custom", "existing"}:
            continue
        try:
            reference = destination_image_reference({**payload, "image_mode": mode})
            present = client.inspect_image(reference)
            if present:
                result[mode] = {"status": "local", "reference": reference, "image_id": present.get("Id")}
            elif mode == "existing":
                result[mode] = {"status": "missing", "reference": reference}
            else:
                if reference not in checked:
                    checked[reference] = registry_image_status(reference)
                result[mode] = checked[reference]
        except AppError:
            result[mode] = {"status": "invalid", "reference": source}
    source_id = str(payload.get("source_image_id") or "")
    match = client.inspect_image(source_id) if IMAGE_ID_RE.fullmatch(source_id) else None
    result["matching_destination"] = {"status": "local" if match else "missing", "reference": source_id}
    return result


def destination_preflight(plan: dict[str, Any]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    client = DockerClient()
    destination_name = str(plan.get("destination_name") or plan.get("container_name") or "").strip()
    name_policy = str(plan.get("destination_name_policy") or "error")
    existing_container = find_container_by_name(destination_name) if destination_name else None
    if not destination_name:
        issues.append(conflict("name_required", "Destination container name is required.", actions=[{"id": "name_change", "label": "Enter a name"}]))
    elif existing_container:
        existing_name = container_summary(existing_container)["name"]
        context = {"container_name": existing_name, "container_id": existing_container.get("Id", "")}
        if name_policy == "replace" and plan.get("destination_name_replace_confirmed"):
            warnings.append(conflict("name_replace", f"Existing destination container {existing_name} will be stopped and retained under a backup name before recreation.", context=context))
        else:
            issues.append(conflict(
                "name_conflict",
                f"A container named {destination_name} already exists.",
                context=context,
                actions=[
                    {"id": "name_change", "label": "Rename migrated container"},
                    {"id": "name_replace", "label": "Remove and replace", "danger": True},
                ],
            ))

    total_size = 0
    destination_paths: list[str] = []
    seen_destinations: set[str] = set()
    try:
        groups = storage_groups(plan)
    except AppError as exc:
        issues.append(conflict("shared_mapping", str(exc)))
        groups = []
    for group in groups:
        parent=group[0]
        for child in group[1:]:
            if child.get("type")=="bind" and child.get("destination_path")!=parent.get("destination_path"):
                warnings.append(conflict("nested_bind",f"Nested mapping {child['destination_path']} is included in the parent transfer {parent['destination_path']}; both Docker mounts will be retained."))
    for mapping in plan.get("mounts") or []:
        if mapping.get("selected", True) and runtime_socket(mapping):
            try:
                check_runtime_socket(mapping)
                warnings.append(conflict("runtime_socket", "Docker socket will be reconnected, not transferred; grants host Docker control."))
            except (AppError, OSError) as exc:
                issues.append(conflict("runtime_socket", str(exc)))
    for mapping_index, mapping in enumerate([group[0] for group in groups]):
        if not mapping.get("selected", True):
            continue
        mount_id = str(mapping.get("id") or f"mount-{mapping_index}")
        context_base = {"mount_id": mount_id, "mount_index": mapping_index, "target": mapping.get("target"), "source": mapping.get("source")}
        if not mapping.get("supported", True):
            issues.append(conflict(
                "unsupported_mount",
                f"Unsupported source mount: {mapping.get('source') or mapping.get('target')}",
                context=context_base,
                actions=[{"id": "mount_skip", "label": "Skip this mount"}],
            ))
            continue
        if mapping.get("exists") is False:
            issues.append(conflict(
                "source_missing",
                f"Source path does not exist: {mapping.get('source')}",
                context=context_base,
                actions=[{"id": "mount_skip", "label": "Skip this mount"}],
            ))
        mount_type = mapping.get("type")
        policy = str(mapping.get("existing_policy") or "error")
        if mount_type == "bind":
            try:
                destination = validate_host_path(str(mapping.get("destination_path") or ""))
                destination_paths.append(destination)
                context = {**context_base, "destination": destination}
                if destination in seen_destinations:
                    issues.append(conflict(
                        "duplicate_destination",
                        f"Multiple mounts target the same destination path: {destination}",
                        context=context,
                        actions=[
                            {"id": "path_change", "label": "Choose another path"},
                            {"id": "mount_skip", "label": "Skip this mount"},
                        ],
                    ))
                seen_destinations.add(destination)
                local = host_to_local(destination)
                occupied = local.exists() and (not local.is_dir() or any(local.iterdir()))
                if occupied:
                    if policy == "merge":
                        warnings.append(conflict("path_merge", f"Source files will overwrite matching files at {destination}; destination-only files will be kept.", context=context))
                    elif policy == "replace" and mapping.get("destructive_confirmed"):
                        warnings.append(conflict("path_replace", f"Existing contents at {destination} will be backed up before replacement.", context=context))
                    else:
                        issues.append(conflict(
                            "path_not_empty",
                            f"Destination path is not empty: {destination}",
                            context=context,
                            actions=[
                                {"id": "path_merge", "label": "Overwrite / merge"},
                                {"id": "path_replace", "label": "Delete and replace", "danger": True},
                                {"id": "path_change", "label": "Choose another path"},
                            ],
                        ))
            except (AppError, OSError) as exc:
                issues.append(conflict(
                    "invalid_path",
                    str(exc),
                    context=context_base,
                    actions=[{"id": "path_change", "label": "Choose another path"}, {"id": "mount_skip", "label": "Skip this mount"}],
                ))
        elif mount_type == "volume":
            volume_name = str(mapping.get("destination_volume") or "").strip()
            context = {**context_base, "volume_name": volume_name}
            if not volume_name:
                issues.append(conflict("volume_required", "A destination volume name is required.", context=context, actions=[{"id": "volume_rename", "label": "Enter volume name"}, {"id": "mount_skip", "label": "Skip this mount"}]))
            elif volume_name in seen_destinations:
                issues.append(conflict("duplicate_destination", f"Multiple mounts target Docker volume {volume_name}.", context=context, actions=[{"id": "volume_rename", "label": "Use another volume name"}, {"id": "mount_skip", "label": "Skip this mount"}]))
            else:
                existing_volume = client.inspect_volume(volume_name)
                if existing_volume:
                    users = volume_container_users(volume_name)
                    replace_id = str((existing_container or {}).get("Id") or "") if name_policy == "replace" and plan.get("destination_name_replace_confirmed") else ""
                    blocking_users = [user for user in users if user.get("id") != replace_id]
                    context["users"] = blocking_users
                    if policy == "merge":
                        warnings.append(conflict("volume_merge", f"Source files will overwrite matching files in Docker volume {volume_name}; destination-only files will be kept.", context=context))
                    elif policy == "replace" and mapping.get("destructive_confirmed") and blocking_users:
                        names = ", ".join(user.get("name", "container") for user in blocking_users)
                        issues.append(conflict(
                            "volume_in_use",
                            f"Docker volume {volume_name} cannot be deleted because it is used by: {names}.",
                            context=context,
                            actions=[
                                {"id": "volume_merge", "label": "Overwrite / merge"},
                                {"id": "volume_skip", "label": "Skip data transfer"},
                                {"id": "volume_rename", "label": "Use another volume name"},
                            ],
                        ))
                    elif policy == "replace" and mapping.get("destructive_confirmed"):
                        warnings.append(conflict("volume_replace", f"Docker volume {volume_name} contents will be backed up before replacement.", context=context))
                    elif policy == "skip":
                        warnings.append(conflict("volume_skip", f"Existing Docker volume {volume_name} will be mounted without transferring source volume data.", context=context))
                    else:
                        actions = [
                            {"id": "volume_merge", "label": "Overwrite / merge"},
                            {"id": "volume_skip", "label": "Skip data transfer"},
                            {"id": "volume_rename", "label": "Use another volume name"},
                        ]
                        if not blocking_users:
                            actions.insert(1, {"id": "volume_replace", "label": "Delete and recreate", "danger": True})
                        issues.append(conflict(
                            "volume_exists",
                            f"Docker volume {volume_name} already exists.",
                            context=context,
                            actions=actions,
                        ))
                seen_destinations.add(volume_name)
        size = mapping.get("size_bytes")
        if isinstance(size, int) and size > 0 and not (mount_type == "volume" and policy == "skip"):
            total_size += size

    if not issues:
        try:
            inspect_destination_storage(plan, client, existing_container)
        except (AppError, OSError) as exc:
            issues.append(conflict("storage_safety", str(exc)))
    replace_container_id = str((existing_container or {}).get("Id") or "") if name_policy == "replace" and plan.get("destination_name_replace_confirmed") else ""
    used = published_ports_in_use(replace_container_id or None)
    requested_ports: set[tuple[str, str, str]] = set()
    for port_index, port in enumerate(plan.get("ports") or []):
        host_port = str(port.get("destination_host_port") or "")
        protocol = str(port.get("protocol") or "tcp")
        host_ip = str(port.get("host_ip") or "")
        context = {"port_index": port_index, "host_port": host_port, "host_ip": host_ip, "protocol": protocol, "target": port.get("target")}
        if host_ip and host_ip not in {"0.0.0.0", "::"}:
            try:
                host_ip = validate_ipv4(host_ip, field="Published host IP")
                context["host_ip"] = host_ip
            except AppError as exc:
                issues.append(conflict("invalid_host_ip", str(exc), context=context, actions=[{"id": "port_host_ip_change", "label": "Change host IP"}, {"id": "port_host_ip_clear", "label": "Use all interfaces"}]))
                continue
        if not host_port.isdigit() or not 1 <= int(host_port) <= 65535:
            issues.append(conflict("invalid_port", f"Invalid destination port: {host_port}", context=context, actions=[{"id": "port_change", "label": "Enter another port"}, {"id": "port_auto", "label": "Find available port"}]))
            continue
        requested_key = (host_ip, host_port, protocol)
        internal_conflict = any(
            other_port == host_port
            and other_protocol == protocol
            and (other_ip == host_ip or other_ip in {"", "0.0.0.0", "::"} or host_ip in {"", "0.0.0.0", "::"})
            for other_ip, other_port, other_protocol in requested_ports
        )
        wildcard_conflict = any(
            existing_port == host_port
            and existing_protocol == protocol
            and (existing_ip == host_ip or existing_ip in {"", "0.0.0.0", "::"} or host_ip in {"", "0.0.0.0", "::"})
            for existing_ip, existing_port, existing_protocol in used
        )
        if internal_conflict or wildcard_conflict:
            suggested = next_available_port(used, requested_ports, protocol, host_ip, int(host_port))
            context["suggested_port"] = suggested
            code = "duplicate_port" if internal_conflict else "port_conflict"
            message = f"Destination port {host_ip or '*'}:{host_port}/{protocol} conflicts with another requested mapping." if internal_conflict else f"Host port {host_port}/{protocol} is already in use."
            issues.append(conflict(code, message, context=context, actions=[{"id": "port_auto", "label": f"Use {suggested}" if suggested else "Find available port"}, {"id": "port_change", "label": "Choose another port"}]))
        requested_ports.add(requested_key)

    network = plan.get("network") or {}
    mode = str(network.get("mode") or "bridge").strip()
    if any(ord(character) < 32 for character in mode):
        issues.append(conflict("invalid_network", "Network name contains invalid control characters.", context={"network": mode}, actions=[{"id": "network_change", "label": "Choose another network"}, {"id": "network_bridge", "label": "Use bridge"}]))
    if mode in {"bridge", "host", "none", "default"} and network.get("ipv4_address"):
        warnings.append(conflict("static_ip_ignored", f"Static IP is ignored for Docker network mode {mode}."))
    if mode not in {"bridge", "host", "none", "default"} and not mode.startswith("container:"):
        existing_network = client.inspect_network(mode)
        if not existing_network and not network.get("create_if_missing"):
            issues.append(conflict("network_missing", f"Docker network {mode} does not exist.", context={"network": mode}, actions=[{"id": "network_create", "label": "Create matching network"}, {"id": "network_change", "label": "Select another network"}, {"id": "network_bridge", "label": "Use bridge"}]))
        elif not existing_network:
            warnings.append(conflict("network_create", f"Docker network {mode} will be created."))
        ip = str(network.get("ipv4_address") or "")
        if ip:
            try:
                ip = validate_ipv4(ip, field="Destination static IP")
            except AppError as exc:
                issues.append(conflict("invalid_ip", str(exc), context={"network": mode, "ip": ip}, actions=[{"id": "ip_change", "label": "Enter another IP"}, {"id": "ip_auto", "label": "Use automatic IP"}]))
                ip = ""
        if ip and existing_network:
            containers = existing_network.get("Containers") or {}
            if any(
                container_id != replace_container_id
                and str(value.get("IPv4Address") or "").split("/")[0] == ip
                for container_id, value in containers.items()
            ):
                issues.append(conflict("ip_conflict", f"Static IP {ip} is already assigned on {mode}.", context={"network": mode, "ip": ip}, actions=[{"id": "ip_change", "label": "Choose another IP"}, {"id": "ip_auto", "label": "Use automatic IP"}]))

    for device_index, device in enumerate(plan.get("devices") or []):
        if not device.get("selected", True):
            continue
        path_on_host = str(device.get("source") or "")
        if path_on_host and not (HOST_PREFIX / path_on_host.lstrip("/")).exists():
            issues.append(conflict("device_missing", f"Required device is missing: {path_on_host}", context={"device_index": device_index, "device": path_on_host}, actions=[{"id": "device_change", "label": "Select another device"}, {"id": "device_skip", "label": "Remove device mapping"}]))

    free_bytes = None
    probe_path = None
    for host_path in destination_paths:
        local = host_to_local(host_path)
        probe = local if local.exists() else local.parent
        while not probe.exists() and probe != HOST_PREFIX:
            probe = probe.parent
        try:
            free_bytes = shutil.disk_usage(probe).free
            probe_path = host_path
            break
        except OSError:
            continue
    if free_bytes is not None and total_size and free_bytes < int(total_size * 1.05):
        issues.append(conflict("insufficient_space", f"Destination has insufficient free space for approximately {total_size} bytes.", context={"required_bytes": total_size, "free_bytes": free_bytes}, actions=[{"id": "edit_storage", "label": "Edit destination paths"}]))

    image_mode = str(plan.get("image_mode") or "pull_source")
    try:
        image_reference = destination_image_reference(plan)
        plan["destination_image"] = image_reference
        if image_mode.startswith("pull_") and not client.inspect_image(image_reference):
            checked = registry_image_status(image_reference)
            if checked["status"] == "missing":
                issues.append(conflict("registry_missing", f"Registry image not found: {image_reference}", actions=[{"id": "image_transfer", "label": "Transfer exact source image"}, {"id": "image_custom", "label": "Choose another tag"}]))
            elif checked["status"] != "available":
                warnings.append(conflict("registry_unverified", f"Registry check for {image_reference}: {checked['status']}. Pull may fail; exact transfer is safer."))
        if image_mode == "existing" and not client.inspect_image(image_reference):
            issues.append(conflict("image_missing", f"Image {image_reference} is not present on the destination.", context={"image": image_reference}, actions=[{"id": "image_existing_change", "label": "Choose destination image"}, {"id": "image_custom", "label": "Pull custom tag"}, {"id": "image_transfer", "label": "Transfer exact source image"}]))
    except AppError as exc:
        if image_mode == "existing":
            actions = [
                {"id": "image_existing_change", "label": "Choose destination image"},
                {"id": "image_custom", "label": "Pull custom tag"},
                {"id": "image_transfer", "label": "Transfer exact source image"},
            ]
        else:
            actions = [{"id": "image_custom", "label": "Enter custom tag"}, {"id": "image_transfer", "label": "Transfer exact source image"}]
        issues.append(conflict("image_reference", str(exc), context={"image_mode": image_mode}, actions=actions))

    return {
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
        "free_bytes": free_bytes,
        "estimated_transfer_bytes": total_size,
        "probe_path": probe_path,
        "destination_image": plan.get("destination_image") or "",
    }


def prepare_destination_storage(plan: dict[str, Any], *, transactional: bool = False) -> list[dict[str, Any]]:
    if not transactional:
        apply_destination_container_policy(plan)
    client = DockerClient()
    prepared = []
    for group in storage_groups(plan):
        mapping = group[0]
        policy = str(mapping.get("existing_policy") or "error")
        if mapping.get("type") == "bind":
            destination = validate_host_path(str(mapping["destination_path"]))
            local = host_to_local(destination)
            if policy == "replace":
                if not mapping.get("destructive_confirmed"):
                    raise AppError(f"Deletion of {destination} was not confirmed", 409)
                clear_destination_path(destination, is_file=bool(mapping.get("is_file")))
            elif mapping.get("is_file"):
                local.parent.mkdir(parents=True, exist_ok=True)
            else:
                local.mkdir(parents=True, exist_ok=True)
            prepared.append({**mapping, "destination_path": destination, "transfer_data": True})
        elif mapping.get("type") == "volume":
            volume_name = str(mapping.get("destination_volume") or "").strip()
            volume = client.inspect_volume(volume_name)
            if policy == "replace" and volume is not None:
                if not mapping.get("destructive_confirmed"):
                    raise AppError(f"Deletion of Docker volume {volume_name} was not confirmed", 409)
                if transactional:
                    clear_destination_path(str(volume["Mountpoint"]))
                else:
                    client.remove_volume(volume_name)
                    volume = None
            if volume is None:
                if policy == "skip":
                    raise AppError(f"Docker volume {volume_name} does not exist and cannot be skipped", 409)
                volume = client.create_volume(volume_name, {"com.unraid.migrator.job_id": str(plan["job_id"])}) if transactional else client.create_volume(volume_name)
            mountpoint = str(volume.get("Mountpoint") or f"/var/lib/docker/volumes/{volume_name}/_data")
            local = host_to_local(mountpoint)
            local.mkdir(parents=True, exist_ok=True)
            prepared.append({**mapping, "destination_path": mountpoint, "destination_volume": volume_name, "transfer_data": policy != "skip"})
    expanded = []
    for group, primary in zip(storage_groups(plan), prepared):
        expanded.append(primary)
        for alias in group[1:]:
            expanded.append({**primary, **alias, "destination_path": alias["destination_path"] if alias.get("type")=="bind" else primary["destination_path"], "transfer_data": False})
    for mapping in plan.get("mounts") or []:
        if mapping.get("selected", True) and runtime_socket(mapping):
            check_runtime_socket(mapping)
            expanded.append({**mapping, "transfer_data": False})
    return expanded

def ensure_destination_network(plan: dict[str, Any]) -> None:
    network = plan.get("network") or {}
    mode = str(network.get("mode") or "bridge")
    if mode in {"bridge", "host", "none", "default"} or mode.startswith("container:"):
        return
    client = DockerClient()
    if client.inspect_network(mode):
        return
    if not network.get("create_if_missing"):
        raise AppError(f"Destination network {mode} does not exist", 409)
    blueprint = network.get("blueprint") or {}
    payload = {
        "Name": mode,
        "Driver": blueprint.get("Driver") or "bridge",
        "Internal": bool(blueprint.get("Internal")),
        "Attachable": bool(blueprint.get("Attachable")),
        "Ingress": False,
        "IPAM": blueprint.get("IPAM") or {},
        "Options": blueprint.get("Options") or {},
        "Labels": {**(blueprint.get("Labels") or {}), "com.unraid.migrator.managed": "true"},
        "CheckDuplicate": True,
    }
    client.create_network(payload)


def sanitize_host_config(original: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "Binds",
        "LogConfig",
        "NetworkMode",
        "PortBindings",
        "RestartPolicy",
        "AutoRemove",
        "VolumeDriver",
        "CapAdd",
        "CapDrop",
        "CgroupnsMode",
        "Dns",
        "DnsOptions",
        "DnsSearch",
        "ExtraHosts",
        "GroupAdd",
        "IpcMode",
        "Cgroup",
        "OomScoreAdj",
        "PidMode",
        "Privileged",
        "PublishAllPorts",
        "ReadonlyRootfs",
        "SecurityOpt",
        "StorageOpt",
        "Tmpfs",
        "UTSMode",
        "UsernsMode",
        "ShmSize",
        "Sysctls",
        "Runtime",
        "ConsoleSize",
        "Isolation",
        "CpuShares",
        "Memory",
        "NanoCpus",
        "CgroupParent",
        "BlkioWeight",
        "BlkioWeightDevice",
        "BlkioDeviceReadBps",
        "BlkioDeviceWriteBps",
        "BlkioDeviceReadIOps",
        "BlkioDeviceWriteIOps",
        "CpuPeriod",
        "CpuQuota",
        "CpuRealtimePeriod",
        "CpuRealtimeRuntime",
        "CpusetCpus",
        "CpusetMems",
        "Devices",
        "DeviceCgroupRules",
        "DeviceRequests",
        "MemoryReservation",
        "MemorySwap",
        "MemorySwappiness",
        "OomKillDisable",
        "PidsLimit",
        "Ulimits",
        "CpuCount",
        "CpuPercent",
        "IOMaximumIOps",
        "IOMaximumBandwidth",
        "MaskedPaths",
        "ReadonlyPaths",
        "Init",
    }
    result = {key: copy.deepcopy(value) for key, value in original.items() if key in allowed and value not in (None, [], {}, "")}
    result["AutoRemove"] = False
    return result


def build_container_payload(source_inspect: dict[str, Any], plan: dict[str, Any], prepared_mounts: list[dict[str, Any]]) -> dict[str, Any]:
    source_config = source_inspect.get("Config") or {}
    config_keys = {
        "Hostname",
        "Domainname",
        "User",
        "AttachStdin",
        "AttachStdout",
        "AttachStderr",
        "ExposedPorts",
        "Tty",
        "OpenStdin",
        "StdinOnce",
        "Env",
        "Cmd",
        "Healthcheck",
        "ArgsEscaped",
        "Image",
        "Volumes",
        "WorkingDir",
        "Entrypoint",
        "NetworkDisabled",
        "MacAddress",
        "OnBuild",
        "Labels",
        "StopSignal",
        "StopTimeout",
        "Shell",
    }
    payload = {key: copy.deepcopy(value) for key, value in source_config.items() if key in config_keys and value is not None}
    payload["Image"] = container_image_reference(plan)
    payload.pop("Hostname", None)
    payload.pop("MacAddress", None)

    host_config = sanitize_host_config(source_inspect.get("HostConfig") or {})
    binds = []
    for mapping in prepared_mounts:
        target = str(mapping.get("target") or "")
        mode = str(mapping.get("mode") or ("rw" if mapping.get("rw", True) else "ro"))
        if mapping.get("type") == "volume":
            binds.append(f"{mapping['destination_volume']}:{target}:{mode}")
        else:
            binds.append(f"{mapping['destination_path']}:{target}:{mode}")
    host_config["Binds"] = binds

    port_bindings: dict[str, list[dict[str, str]]] = {}
    for port in plan.get("ports") or []:
        key = f"{port['target']}/{port.get('protocol') or 'tcp'}"
        port_bindings.setdefault(key, []).append(
            {
                "HostIp": str(port.get("host_ip") or ""),
                "HostPort": str(port.get("destination_host_port") or ""),
            }
        )
    host_config["PortBindings"] = port_bindings
    host_config["Devices"] = [
        {
            "PathOnHost": str(device.get("source") or ""),
            "PathInContainer": str(device.get("target") or device.get("source") or ""),
            "CgroupPermissions": str(device.get("permissions") or "rwm"),
        }
        for device in (plan.get("devices") or [])
        if device.get("selected", True) and device.get("source")
    ]
    network = plan.get("network") or {}
    mode = str(network.get("mode") or "bridge")
    host_config["NetworkMode"] = mode
    payload["HostConfig"] = host_config

    if mode not in {"bridge", "host", "none", "default"} and not mode.startswith("container:"):
        endpoint: dict[str, Any] = {"Aliases": network.get("aliases") or []}
        if network.get("ipv4_address"):
            endpoint["IPAMConfig"] = {"IPv4Address": network["ipv4_address"]}
        payload["NetworkingConfig"] = {"EndpointsConfig": {mode: endpoint}}
    return payload


def minimal_unraid_template(plan: dict[str, Any], prepared_mounts: list[dict[str, Any]]) -> str:
    root = ET.Element("Container", {"version": "2"})
    values = {
        "Name": plan["destination_name"],
        "Repository": template_image_reference(plan),
        "Registry": "",
        "Network": (plan.get("network") or {}).get("mode", "bridge"),
        "MyIP": (plan.get("network") or {}).get("ipv4_address", ""),
        "Shell": "sh",
        "Privileged": str(bool(plan.get("privileged"))).lower(),
        "Support": "",
        "Project": "",
        "Overview": f"Migrated by {APP_NAME}.",
        "Category": "Tools:",
        "WebUI": "",
        "TemplateURL": "",
        "Icon": "",
        "ExtraParams": "",
        "PostArgs": "",
        "CPUset": "",
        "DateInstalled": str(int(time.time())),
        "DonateText": "",
        "DonateLink": "",
        "Requires": "",
    }
    for key, value in values.items():
        child = ET.SubElement(root, key)
        child.text = str(value)
    for mapping in prepared_mounts:
        value = mapping.get("destination_volume") if mapping.get("type") == "volume" else mapping.get("destination_path")
        node = ET.SubElement(
            root,
            "Config",
            {
                "Name": f"Storage {mapping.get('target')}",
                "Target": str(mapping.get("target") or ""),
                "Default": str(value or ""),
                "Mode": str(mapping.get("mode") or "rw"),
                "Description": "Migrated storage mapping",
                "Type": "Path",
                "Display": "always",
                "Required": "true",
                "Mask": "false",
            },
        )
        node.text = str(value or "")
    for index, port in enumerate(plan.get("ports") or [], start=1):
        node = ET.SubElement(
            root,
            "Config",
            {
                "Name": f"Host Port {index}",
                "Target": str(port["target"]),
                "Default": str(port["destination_host_port"]),
                "Mode": str(port.get("protocol") or "tcp"),
                "Description": "Migrated port mapping",
                "Type": "Port",
                "Display": "always",
                "Required": "false",
                "Mask": "false",
            },
        )
        node.text = str(port["destination_host_port"])
    rough = ET.tostring(root, encoding="utf-8")
    return minidom.parseString(rough).toprettyxml(indent="  ")


def rewrite_unraid_template(xml_text: str | None, plan: dict[str, Any], prepared_mounts: list[dict[str, Any]]) -> str:
    if not xml_text:
        return minimal_unraid_template(plan, prepared_mounts)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return minimal_unraid_template(plan, prepared_mounts)
    replacements = {
        "Name": plan["destination_name"],
        "Repository": template_image_reference(plan),
        "Network": (plan.get("network") or {}).get("mode", "bridge"),
        "MyIP": (plan.get("network") or {}).get("ipv4_address", ""),
    }
    for tag, value in replacements.items():
        node = root.find(tag)
        if node is None:
            node = ET.SubElement(root, tag)
        node.text = str(value)
    webui = root.find("WebUI")
    source_lan_ip = str(plan.get("source_lan_ip") or "")
    destination_lan_ip = str(plan.get("destination_lan_ip") or "")
    if webui is not None and webui.text and source_lan_ip and destination_lan_ip:
        webui.text = webui.text.replace(source_lan_ip, destination_lan_ip)
    mount_by_target = {str(item.get("target")): item for item in prepared_mounts}
    port_by_target = {
        (str(item.get("target")), str(item.get("protocol") or "tcp")): item
        for item in plan.get("ports") or []
    }
    for node in root.findall("Config"):
        config_type = node.attrib.get("Type")
        target = node.attrib.get("Target", "")
        if config_type == "Path" and target not in mount_by_target:
            root.remove(node)
        elif config_type == "Path" and target in mount_by_target:
            mapping = mount_by_target[target]
            value = mapping.get("destination_volume") if mapping.get("type") == "volume" else mapping.get("destination_path")
            node.text = str(value or "")
            node.set("Default", str(value or ""))
        elif config_type == "Port":
            protocol = node.attrib.get("Mode", "tcp").split(",")[0]
            port = port_by_target.get((target, protocol)) or port_by_target.get((target, "tcp"))
            if port:
                value = str(port.get("destination_host_port") or "")
                node.text = value
                node.set("Default", value)
    rough = ET.tostring(root, encoding="utf-8")
    return minidom.parseString(rough).toprettyxml(indent="  ")


def destination_template_path(container_name: str) -> Path:
    current = HOST_PREFIX
    if current.is_symlink():
        raise AppError("Unsafe template mount", 409)
    for part in Path(TEMPLATE_HOST_DIR).parts[1:]:
        current = current / part
        if current.is_symlink():
            raise AppError("Symlinked template directory is not supported", 409)
    path = current / ("my-" + safe_name(container_name) + ".xml")
    if path.is_symlink():
        raise AppError("Destination template is a symlink", 409)
    return path


def save_unraid_template(container_name: str, xml_text: str) -> str:
    path = destination_template_path(container_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(xml_text)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    return path.name


# ---------- temporary rsync daemon ----------


def stop_rsync_daemon(job_id: str | None = None) -> None:
    with RSYNC_LOCK:
        if not ACTIVE_RSYNC:
            return
        if job_id and ACTIVE_RSYNC.get("job_id") != job_id:
            return
        process: subprocess.Popen | None = ACTIVE_RSYNC.get("process")
        if process:
            # Terminate the entire receiver group, including forked connections.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process and process.stderr:
            process.stderr.close()
        for key in ("config", "secrets", "pid", "log"):
            path = ACTIVE_RSYNC.get(key)
            if path:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass
        ACTIVE_RSYNC.clear()


def start_rsync_daemon_for_local_path(
    job_id: str,
    local: Path,
    source_ip: str,
    *,
    is_file: bool = False,
) -> dict[str, Any]:
    """Start a temporary authenticated rsync receiver for a local path.

    The normal storage migration path is rooted below /host. Exact image
    archives live below /data/tmp, so they use this lower-level helper while
    retaining the same source-IP restriction and one-time password.
    """
    local = local.resolve()
    module_path = local.parent if is_file else local
    module_path.mkdir(parents=True, exist_ok=True)
    if not source_ip:
        raise AppError("Source server LAN IP is not configured", 409)
    source_ip = validate_ipv4(source_ip, field="Source server LAN IP")
    with RSYNC_LOCK:
        if ACTIVE_RSYNC and ACTIVE_RSYNC.get("job_id") != job_id:
            raise AppError("Another migration owns the rsync receiver", 409)
        stop_rsync_daemon()
        RSYNC_DIR.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(24)
        module = f"migration_{safe_name(job_id)[:32]}"
        base = RSYNC_DIR / safe_name(job_id)
        config_path = base.with_suffix(".conf")
        secrets_path = base.with_suffix(".secrets")
        pid_path = base.with_suffix(".pid")
        log_path = base.with_suffix(".log")
        secrets_path.write_text(f"migrator:{token}\n", encoding="utf-8")
        os.chmod(secrets_path, 0o600)
        config = f"""pid file = {pid_path}
log file = {log_path}
use chroot = no
read only = false
list = false
max connections = 1
uid = 0
gid = 0
munge symlinks = no
hosts allow = {source_ip}
hosts deny = *
timeout = 900
[{module}]
path = {module_path}
auth users = migrator
secrets file = {secrets_path}
read only = false
write only = false
list = false
"""
        config_path.write_text(config, encoding="utf-8")
        os.chmod(config_path, 0o600)
        process = subprocess.Popen(
            ["rsync", "--daemon", "--no-detach", f"--port={RSYNC_PORT}", f"--config={config_path}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        deadline = time.time() + 8
        while time.time() < deadline:
            if process.poll() is not None:
                error = process.stderr.read() if process.stderr else ""
                raise AppError(f"Could not start rsync receiver: {error.strip()}", 500)
            try:
                with socket.create_connection(("127.0.0.1", RSYNC_PORT), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            process.terminate()
            raise AppError("Rsync receiver did not open its transfer port", 500)
        ACTIVE_RSYNC.update(
            {
                "job_id": job_id,
                "process": process,
                "module": module,
                "password": token,
                "config": str(config_path),
                "secrets": str(secrets_path),
                "pid": str(pid_path),
                "log": str(log_path),
            }
        )
        return {
            "module": module,
            "username": "migrator",
            "password": token,
            "port": RSYNC_PORT,
            "target_suffix": local.name if is_file else "",
        }


def start_rsync_daemon(job_id: str, destination_path: str, source_ip: str, is_file: bool = False) -> dict[str, Any]:
    destination_path = validate_host_path(destination_path)
    local = host_to_local(destination_path)
    assert_no_nested_mounts(local)
    return start_rsync_daemon_for_local_path(job_id, local, source_ip, is_file=is_file)


def run_rsync_local_path(
    local: Path,
    receiver: dict[str, Any],
    destination_ip: str,
    *,
    final_pass: bool,
    delete_destination: bool = True,
    progress_callback=None,
    log_callback=None,
    label: str | None = None,
) -> None:
    local = local.resolve()
    if not local.exists():
        raise AppError(f"Source path does not exist: {local}", 409)
    source_arg = str(local)
    if local.is_dir():
        source_arg = source_arg.rstrip("/") + "/"
    remote = f"rsync://{receiver['username']}@{destination_ip}:{receiver['port']}/{receiver['module']}/"
    if receiver.get("target_suffix"):
        remote += receiver["target_suffix"]
    command = [
        "rsync",
        "-aHAX",
        "--numeric-ids",
        "--partial",
        "--partial-dir=.unraid-migrator-partial",
        "--human-readable",
        "--info=progress2,stats2",
        "--timeout=120",
        "--contimeout=30",
    ]
    if final_pass and delete_destination:
        command.extend(["--delete-delay", "--delete-excluded"])
    command.extend([source_arg, remote])
    env = os.environ.copy()
    env["RSYNC_PASSWORD"] = receiver["password"]
    if log_callback:
        description = label or str(local)
        log_callback(f"Starting {'final' if final_pass else 'initial'} sync for {description}")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    assert process.stdout is not None
    for line in process.stdout:
        clean = line.strip()
        match = RSYNC_PROGRESS_RE.search(clean)
        if match and progress_callback:
            progress_callback(int(match.group(1).replace(",", "")), int(match.group(2)))
        elif clean and log_callback:
            log_callback(f"rsync: {clean[:500]}")
    code = process.wait()
    process.stdout.close()
    if code != 0:
        raise AppError(f"Rsync exited with code {code}", 500)


def run_rsync(
    source_path: str,
    receiver: dict[str, Any],
    destination_ip: str,
    *,
    final_pass: bool,
    delete_destination: bool = True,
    progress_callback=None,
    log_callback=None,
) -> None:
    local = host_to_local(source_path)
    assert_no_nested_mounts(local)
    run_rsync_local_path(
        local,
        receiver,
        destination_ip,
        final_pass=final_pass,
        delete_destination=delete_destination,
        progress_callback=progress_callback,
        log_callback=log_callback,
        label=source_path,
    )


# ---------- jobs ----------


def job_path(job_id: str) -> Path:
    return JOBS_DIR / f"{safe_name(job_id)}.json"


def create_job(plan: dict[str, Any]) -> dict[str, Any]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job_id = str(uuid.uuid4())
    job = {
        "id": job_id,
        "status": "queued",
        "phase": "queued",
        "progress_percent": 0,
        "bytes_transferred": 0,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "completed_at": None,
        "error": None,
        "plan": plan,
        "logs": [],
        "source_was_running": False,
        "source_stopped": False,
        "destination_container_id": None,
        "destination_template": None,
    }
    atomic_write_json(job_path(job_id), job)
    return job


def load_job(job_id: str) -> dict[str, Any]:
    path = job_path(job_id)
    if not path.exists():
        raise AppError("Migration job not found", 404)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError("Migration job state is corrupt", 500) from exc


def update_job(job_id: str, **changes: Any) -> dict[str, Any]:
    with JOBS_LOCK:
        job = load_job(job_id)
        job.update(changes)
        job["updated_at"] = utc_now()
        atomic_write_json(job_path(job_id), job)
        return job


def job_log(job_id: str, message: str) -> None:
    with JOBS_LOCK:
        job = load_job(job_id)
        logs = job.setdefault("logs", [])
        logs.append({"time": utc_now(), "message": message})
        if len(logs) > 500:
            del logs[:-500]
        job["updated_at"] = utc_now()
        atomic_write_json(job_path(job_id), job)
    LOG.info("job=%s %s", job_id, message)


def delete_history_jobs(category, job_ids=None):
    """Remove selected terminal records; never touch containers or transaction journals."""
    allowed = {"failed"} if category == "failed" else {"completed", "rolled_back"} if category == "finished" else set()
    if not allowed:
        raise AppError("Invalid history category", 400)
    if job_ids is not None:
        if not isinstance(job_ids, list) or len(job_ids) > 100:
            raise AppError("Invalid job selection", 400)
        for job_id in job_ids:
            try:
                if str(uuid.UUID(job_id)) != job_id:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                raise AppError("Invalid job ID", 400)
    deleted = []
    protected = []
    with MIGRATION_START_LOCK, JOBS_LOCK:
        paths = list(JOBS_DIR.glob("*.json")) if job_ids is None else [job_path(job_id) for job_id in job_ids]
        for path in paths:
            if not path.is_file() or path.is_symlink():
                continue
            job = json.loads(path.read_text(encoding="utf-8"))
            job_id = job.get("id")
            thread = JOB_THREADS.get(job_id)
            if job.get("status") not in allowed or (thread and thread.is_alive()):
                protected.append(job_id)
                continue
            path.unlink()
            deleted.append(job_id)
    return {"deleted": deleted, "protected": protected}


def list_jobs() -> list[dict[str, Any]]:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    result = []
    for path in JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            result.append(job)
        except (OSError, json.JSONDecodeError):
            continue
    result.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return result[:100]


def destination_call(plan: dict[str, Any], path: str, payload: Any | None = None, method: str = "POST", timeout: int = PEER_TIMEOUT) -> Any:
    destination_id = plan["destination_server_id"]
    local_id = load_state()["server_id"]
    if destination_id == local_id:
        raise AppError("Internal destination call cannot target the local source agent", 500)
    if method == "POST" and plan.get("_job_id"):
        payload = {**(payload or {}), "job_id": plan["_job_id"]}
    return signed_peer_json(destination_id, path, method, payload, timeout=timeout)


def _image_task_snapshot(task_id: str) -> dict[str, Any]:
    with IMAGE_TASKS_LOCK:
        task = IMAGE_TASKS.get(task_id)
        if not task:
            raise AppError("Unknown destination image task", 404)
        return copy.deepcopy(task)


def start_image_ensure_task(image: str, mode: str) -> dict[str, Any]:
    image = image.strip()
    if mode not in {"pull_source", "pull_configured", "pull_latest", "pull_stable", "pull_custom", "existing"}:
        raise AppError("Unsupported image preparation mode", 400)
    pull_reference = image if mode == "existing" else validate_explicit_image_reference(image)

    client = DockerClient()
    present_info = client.inspect_image(pull_reference)
    present = present_info is not None
    if mode == "existing":
        if not present_info:
            raise AppError(f"Image {pull_reference} is not present on the destination", 409)
        return {
            "ok": True,
            "status": "complete",
            "already_present": True,
            "created_by_job": False,
            "image": image,
            "pull_reference": pull_reference,
            "image_id": str(present_info.get("Id") or ""),
        }
    if present_info:
        return {
            "ok": True,
            "status": "complete",
            "already_present": True,
            "created_by_job": False,
            "image": image,
            "pull_reference": pull_reference,
            "image_id": str(present_info.get("Id") or ""),
        }

    # Reuse one active pull for the exact normalized reference.
    with IMAGE_TASKS_LOCK:
        for existing_id, existing in IMAGE_TASKS.items():
            if existing.get("pull_reference") == pull_reference and existing.get("status") == "pulling":
                return {
                    "ok": True,
                    "status": "pulling",
                    "task_id": existing_id,
                    "image": image,
                    "pull_reference": pull_reference,
                    "reused": True,
                }

    task_id = uuid.uuid4().hex
    task = {
        "id": task_id,
        "image": image,
        "pull_reference": pull_reference,
        "status": "pulling",
        "message": f"Starting pull for {pull_reference}",
        "error": "",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "created_by_job": not present,
        "image_id": "",
    }
    with IMAGE_TASKS_LOCK:
        IMAGE_TASKS[task_id] = task

    def worker() -> None:
        try:
            def progress(message: str) -> None:
                with IMAGE_TASKS_LOCK:
                    current = IMAGE_TASKS.get(task_id)
                    if current:
                        current["message"] = message[:500]
                        current["updated_at"] = utc_now()

            DockerClient().pull_image(pull_reference, progress, timeout=IMAGE_PULL_TIMEOUT)
            prepared = DockerClient().inspect_image(pull_reference)
            if not prepared:
                raise DockerError(f"Image pull ended but {pull_reference} is not present", 502)
            with IMAGE_TASKS_LOCK:
                current = IMAGE_TASKS.get(task_id)
                if current:
                    current.update(
                        status="complete",
                        message=f"Image {pull_reference} is ready",
                        image_id=str(prepared.get("Id") or ""),
                        updated_at=utc_now(),
                    )
        except Exception as exc:
            LOG.exception("Destination image pull failed for %s", pull_reference)
            prepared = None
            try:
                prepared = DockerClient().inspect_image(pull_reference)
            except Exception:
                pass
            with IMAGE_TASKS_LOCK:
                current = IMAGE_TASKS.get(task_id)
                if current:
                    current.update(
                        status="failed",
                        error=str(exc),
                        message="Image pull failed",
                        image_id=str((prepared or {}).get("Id") or ""),
                        updated_at=utc_now(),
                    )

    threading.Thread(target=worker, daemon=True, name=f"image-pull-{task_id[:8]}").start()
    return {
        "ok": True,
        "status": "pulling",
        "task_id": task_id,
        "image": image,
        "pull_reference": pull_reference,
    }


def ensure_destination_image(job_id: str, plan: dict[str, Any]) -> str:
    mode = str(plan.get("image_mode") or "pull_source")
    image = destination_image_reference(plan)
    plan["destination_image"] = image
    job_log(job_id, f"Preparing destination image {image} using mode={mode}")
    result = destination_call(
        plan,
        "/peer/image/ensure",
        {"image": image, "mode": mode},
        timeout=max(10, PEER_TIMEOUT),
    )
    if result.get("status") == "complete":
        image_id = str(result.get("image_id") or "")
        update_job(job_id, destination_image_id=image_id, destination_image_created_by_job=bool(result.get("created_by_job")))
        job_log(job_id, "Destination image is already present" if result.get("already_present") else "Destination image is ready")
        return image_id

    task_id = str(result.get("task_id") or "")
    if not task_id:
        raise AppError("Destination did not return an image-pull task", 502)
    deadline = time.monotonic() + IMAGE_PULL_TIMEOUT
    last_message = ""
    while time.monotonic() < deadline:
        time.sleep(2)
        status = destination_call(plan, "/peer/image/status", {"task_id": task_id}, timeout=max(10, PEER_TIMEOUT))
        message = str(status.get("message") or "")
        if message and message != last_message:
            job_log(job_id, f"Destination image: {message}")
            last_message = message
        elapsed = IMAGE_PULL_TIMEOUT - max(0, int(deadline - time.monotonic()))
        image_progress = 2 + min(13, int((elapsed / max(1, IMAGE_PULL_TIMEOUT)) * 13))
        update_job(job_id, progress_percent=image_progress)
        if status.get("status") == "complete":
            image_id = str(status.get("image_id") or "")
            update_job(job_id, destination_image_id=image_id, destination_image_created_by_job=bool(status.get("created_by_job")))
            job_log(job_id, "Destination image pull completed")
            return image_id
        if status.get("status") == "failed":
            update_job(job_id, destination_image_id=str(status.get("image_id") or ""), destination_image_created_by_job=bool(status.get("created_by_job")))
            detail = status.get("error") or status.get("message") or "unknown error"
            raise AppError(f"Destination image pull failed: {detail}", 502)
    raise AppError(
        f"Destination image pull did not complete within {IMAGE_PULL_TIMEOUT} seconds. "
        "Confirm that the destination can reach the registry, or use Transfer exact source image.",
        504,
    )

def cleanup_destination_image(job_id: str, plan: dict[str, Any]) -> None:
    """Remove an image created by this failed job when it is still unused."""
    job = load_job(job_id)
    if not job.get("destination_image_created_by_job"):
        return
    image_id = str(job.get("destination_image_id") or "")
    if not image_id:
        return
    try:
        result = destination_call(
            plan,
            "/peer/image/cleanup",
            {"image": str(plan.get("image") or ""), "image_id": image_id},
            timeout=max(10, PEER_TIMEOUT),
        )
        if result.get("removed"):
            job_log(job_id, f"Removed unused destination image created by this failed migration: {image_id[:19]}")
        elif result.get("reason") == "in-use":
            job_log(job_id, "Destination image was retained because a container references it")
        elif result.get("reason") not in {"not-found", "image-changed"}:
            job_log(job_id, f"Destination image cleanup was skipped: {result.get('reason', 'unknown reason')}")
    except Exception as exc:
        job_log(job_id, f"Could not clean the destination image created by this job: {exc}")


def save_image_archive(image: str, destination: Path, progress_callback=None) -> None:
    """Save an exact image archive, preferring Docker's supported CLI.

    The CLI handles Docker API streaming details and produces clearer stderr
    than a raw HTTP connection. A raw-API fallback remains for development
    environments where docker-cli is unavailable.
    """
    docker_cli = shutil.which("docker")
    if not docker_cli:
        DockerClient().save_image(image, destination, progress_callback)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    process = subprocess.Popen(
        [docker_cli, "image", "save", "--output", str(destination), image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    while process.poll() is None:
        if progress_callback and destination.exists():
            progress_callback(destination.stat().st_size)
        time.sleep(0.5)
    stderr = process.stderr.read().strip() if process.stderr else ""
    if process.stderr:
        process.stderr.close()
    if process.returncode != 0:
        destination.unlink(missing_ok=True)
        raise AppError(f"Docker image save failed: {stderr or f'exit code {process.returncode}'}", 502)
    if not destination.is_file() or destination.stat().st_size <= 0:
        raise AppError("Docker image save completed without producing an archive", 502)
    if progress_callback:
        progress_callback(destination.stat().st_size)


def load_image_archive(source: Path, log_callback=None) -> None:
    """Load an exact image archive, preferring Docker's supported CLI."""
    docker_cli = shutil.which("docker")
    if not docker_cli:
        DockerClient().load_image(source, log_callback)
        return
    process = subprocess.Popen(
        [docker_cli, "image", "load", "--input", str(source)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    output_tail: list[str] = []
    assert process.stdout is not None
    for line in process.stdout:
        clean = line.strip()
        if clean:
            output_tail.append(clean)
            output_tail = output_tail[-20:]
            if log_callback:
                log_callback(f"Image load: {clean[:500]}")
    code = process.wait()
    process.stdout.close()
    if code != 0:
        detail = "; ".join(output_tail[-5:])
        raise AppError(f"Docker image load failed: {detail or f'exit code {code}'}", 502)


def incoming_image_path(job_id: str) -> Path:
    return TMP_DIR / "incoming-images" / safe_name(job_id) / "image.tar"


def prepare_image_transfer_receiver(job_id: str, source_ip: str) -> dict[str, Any]:
    if not job_id:
        raise AppError("Migration job ID is required", 400)
    destination = incoming_image_path(job_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    receiver = start_rsync_daemon_for_local_path(job_id, destination, source_ip, is_file=True)
    partial = destination.parent / ".unraid-migrator-partial" / destination.name
    if partial.exists():
        receiver["resume_bytes"] = partial.stat().st_size
    else:
        receiver["resume_bytes"] = destination.stat().st_size if destination.exists() else 0
    return receiver


def load_transferred_image(job_id: str, image: str, expected_hash: str, expected_size: int) -> dict[str, Any]:
    if not job_id:
        raise AppError("Migration job ID is required", 400)
    if not IMAGE_ID_RE.fullmatch(image):
        raise AppError("Exact image transfer requires an immutable sha256 image ID", 400)
    source = incoming_image_path(job_id)
    if not source.is_file():
        raise AppError("Transferred image archive is missing on the destination", 409)
    actual_size = source.stat().st_size
    if expected_size <= 0 or actual_size != expected_size:
        raise AppError(
            f"Transferred image archive size mismatch: expected {expected_size}, received {actual_size}",
            409,
        )
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        while True:
            chunk = handle.read(4 * 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    actual_hash = digest.hexdigest()
    if not hmac.compare_digest(actual_hash, expected_hash):
        raise AppError("Transferred image archive checksum mismatch", 409)

    client = DockerClient()
    before = client.inspect_image(image)
    try:
        load_image_archive(source, lambda message: LOG.info("job=%s %s", job_id, message))
        after = client.inspect_image(image)
        if not after:
            raise DockerError(f"Image load ended but {image} is not present", 502)
        return {
            "ok": True,
            "image_id": str(after.get("Id") or image),
            "created_by_job": before is None,
            "archive_size": actual_size,
        }
    finally:
        shutil.rmtree(source.parent, ignore_errors=True)


def transfer_image_to_peer(job_id: str, plan: dict[str, Any]) -> str:
    image = str(plan.get("source_image_id") or "")
    if not IMAGE_ID_RE.fullmatch(image):
        raise AppError("The immutable source image ID is unavailable", 409)

    temp = TMP_DIR / job_id / "image.tar"
    temp.parent.mkdir(parents=True, exist_ok=True)
    peer = get_peer(plan["destination_server_id"])
    try:
        job_log(job_id, f"Saving local image {image}")
        save_error: Exception | None = None
        for save_attempt in range(1, 3):
            try:
                save_image_archive(
                    image,
                    temp,
                    lambda size: update_job(job_id, bytes_transferred=size, progress_percent=3),
                )
                save_error = None
                break
            except Exception as exc:
                save_error = exc
                temp.unlink(missing_ok=True)
                if save_attempt < 2:
                    job_log(job_id, f"Local Docker image export attempt {save_attempt} failed: {exc}; retrying")
                    time.sleep(2)
        if save_error is not None:
            raise AppError(f"Source Docker image export failed before LAN transfer: {save_error}", 502)
        archive_size = temp.stat().st_size
        job_log(job_id, f"Local image archive saved ({archive_size / (1024 * 1024):.1f} MiB)")

        digest = hashlib.sha256()
        with temp.open("rb") as handle:
            while True:
                chunk = handle.read(4 * 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        file_hash = digest.hexdigest()

        def image_progress(byte_count: int, percent: int) -> None:
            update_job(
                job_id,
                bytes_transferred=byte_count,
                progress_percent=min(15, 3 + int(percent * 12 / 100)),
            )

        last_transfer_error: Exception | None = None
        for attempt in range(1, 4):
            receiver = destination_call(
                plan,
                "/peer/image/transfer/start",
                {"job_id": job_id},
                timeout=max(10, PEER_TIMEOUT),
            )
            resume_bytes = int(receiver.get("resume_bytes") or 0)
            if resume_bytes:
                job_log(job_id, f"Resuming exact-image transfer from {resume_bytes / (1024 * 1024):.1f} MiB")
            elif attempt == 1:
                job_log(job_id, "Transferring exact image archive over the authenticated rsync channel")
            try:
                run_rsync_local_path(
                    temp,
                    receiver,
                    peer["lan_ip"],
                    final_pass=False,
                    delete_destination=False,
                    progress_callback=image_progress,
                    log_callback=lambda message: job_log(job_id, message),
                    label="exact Docker image archive",
                )
                last_transfer_error = None
                break
            except Exception as exc:
                last_transfer_error = exc
                if attempt < 3:
                    job_log(job_id, f"Exact-image transfer attempt {attempt} failed: {exc}; retrying with rsync partial resume")
                    time.sleep(2)
            finally:
                try:
                    destination_call(plan, "/peer/rsync/stop", {"job_id": job_id})
                except Exception as stop_exc:
                    job_log(job_id, f"Could not stop temporary image receiver cleanly: {stop_exc}")
        if last_transfer_error is not None:
            raise AppError(f"Exact image rsync transfer failed after 3 attempts: {last_transfer_error}", 502)

        job_log(job_id, "Exact image archive transferred; loading it into destination Docker")
        result = destination_call(
            plan,
            "/peer/image/transfer/load",
            {
                "job_id": job_id,
                "image": image,
                "sha256": file_hash,
                "size": archive_size,
            },
            timeout=TRANSFER_TIMEOUT,
        )
        image_id = str(result.get("image_id") or "")
        update_job(
            job_id,
            destination_image_id=image_id,
            destination_image_created_by_job=bool(result.get("created_by_job")),
            progress_percent=16,
        )
        job_log(job_id, f"Exact source image loaded on destination: {image_id[:19]}")
        return image_id
    except AppError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise AppError(f"Exact image transfer failed: {exc}", 502) from exc
    finally:
        temp.unlink(missing_ok=True)
        try:
            temp.parent.rmdir()
        except OSError:
            pass


def migration_worker(job_id: str) -> None:
    job = load_job(job_id)
    plan = job["plan"]
    client = DockerClient()
    source_id = plan["container_id"]
    source_was_running = False
    plan["_job_id"] = job_id
    commit_attempted = False
    try:
        update_job(job_id, status="running", phase="analyzing", progress_percent=1, plan=plan)
        destination_call(plan, "/peer/job/reserve", {"job_id": job_id})
        job_log(job_id, "Reading source container configuration")
        source_inspect = client.inspect_container(source_id)
        if is_self_container(str(source_inspect.get("Id") or source_id)) or agent_inspect(source_inspect):
            raise AppError("The migration agent cannot migrate itself", 409)
        source_mounts = {str(m.get("Destination")): m for m in source_inspect.get("Mounts") or []}
        for mapping in plan.get("mounts") or []:
            if not mapping.get("selected", True):
                continue
            original = source_mounts.get(str(mapping.get("target")))
            if not original or original.get("Source") != mapping.get("source") or original.get("Type") != mapping.get("type"):
                raise AppError("Source mounts changed; re-analyze the container before migrating", 409)
            if runtime_socket(mapping):
                check_runtime_socket(mapping)
            else:
                local = host_to_local(str(mapping["source"]))
                assert_no_nested_mounts(local)
                if not (local.is_dir() or local.is_file()) or local.is_file()!=bool(mapping.get("is_file")):
                    raise AppError("Source storage missing or file/directory type changed",409)
        storage_groups(plan)
        if plan.get("image_mode") == "transfer":
            plan["source_image_id"] = str(source_inspect.get("Image") or "")
        source_was_running = bool((source_inspect.get("State") or {}).get("Running"))
        update_job(job_id, source_was_running=source_was_running)

        job_log(job_id, "Running destination preflight")
        preflight = destination_call(plan, "/peer/preflight", plan)
        if not preflight.get("ok"):
            messages = "; ".join(item.get("message", "Preflight failed") for item in preflight.get("issues") or [])
            raise AppError(messages or "Destination preflight failed", 409)
        for warning in preflight.get("warnings") or []:
            job_log(job_id, f"Preflight decision: {warning.get('message', warning.get('code', 'warning'))}")

        update_job(job_id, phase="image", progress_percent=2)
        image_mode = plan.get("image_mode", "pull_source")
        if image_mode == "transfer":
            job_log(job_id, f"Transferring exact local image {plan.get('source_image') or plan.get('image')} to destination")
            destination_image_id = transfer_image_to_peer(job_id, plan)
            plan["destination_image"] = str(plan.get("source_image") or plan.get("image") or "")
        else:
            destination_image_id = ensure_destination_image(job_id, plan)
        plan["resolved_image"] = destination_image_id or destination_image_reference(plan)
        update_job(job_id, plan=plan)

        update_job(job_id, phase="preparing_destination", progress_percent=17)
        prepared_result = destination_call(plan, "/peer/storage/prepare", plan, timeout=TRANSFER_TIMEOUT)
        prepared_mounts = prepared_result["mounts"]
        if prepared_result.get("removed_container_id"):
            job_log(job_id, f"Removed existing destination container selected for replacement: {str(prepared_result['removed_container_id'])[:12]}")
        plan["prepared_mounts"] = prepared_mounts
        update_job(job_id, plan=plan)

        transfer_mounts = [mapping for mapping in prepared_mounts if mapping.get("transfer_data", True)]
        job_log(job_id, f"Prepared {len(prepared_mounts)} container mappings; {len(transfer_mounts)} unique storage transfers")
        if plan.get("initial_sync", True) and transfer_mounts:
            update_job(job_id, phase="initial_sync", progress_percent=20)
            for index, mapping in enumerate(transfer_mounts):
                receiver = destination_call(
                    plan,
                    "/peer/rsync/start",
                    {
                        "job_id": job_id,
                        "destination_path": mapping["destination_path"],
                        "is_file": bool(mapping.get("is_file")),
                    },
                )
                sync_ok = False
                try:
                    def progress(byte_count: int, percent: int, idx=index) -> None:
                        overall = 20 + int(((idx + percent / 100) / max(1, len(transfer_mounts))) * 30)
                        update_job(job_id, bytes_transferred=byte_count, progress_percent=min(50, overall))

                    run_rsync(
                        mapping["source"],
                        receiver,
                        get_peer(plan["destination_server_id"])["lan_ip"],
                        final_pass=False,
                        delete_destination=False,
                        progress_callback=progress,
                        log_callback=lambda message: job_log(job_id, message),
                    )
                    sync_ok = True
                finally:
                    destination_call(plan, "/peer/rsync/stop", {"job_id": job_id, "complete": sync_ok}, timeout=TRANSFER_TIMEOUT)

        update_job(job_id, phase="stopping_source", progress_percent=52)
        current_source = client.inspect_container(source_id)
        source_was_running = bool((current_source.get("State") or {}).get("Running"))
        original_policy = (current_source.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"}
        update_job(job_id, source_was_running=source_was_running, source_stop_intent=True,
                   source_restart_policy=original_policy)
        client.set_restart_policy(source_id, {"Name": "no", "MaximumRetryCount": 0})
        if source_was_running:
            job_log(job_id, f"Stopping source container {plan['container_name']}")
            client.stop_container(source_id)
        if (client.inspect_container(source_id).get("State") or {}).get("Running"):
            raise AppError("Source is still running; refusing cutover", 409)
        for mapping in plan.get("mounts") or []:
            if mapping.get("selected",True) and not runtime_socket(mapping):
                local=host_to_local(str(mapping["source"]))
                assert_no_nested_mounts(local)
                if not (local.is_dir() or local.is_file()) or local.is_file()!=bool(mapping.get("is_file")):
                    raise AppError("Source storage changed before final sync",409)
        update_job(job_id, source_stopped=True)

        update_job(job_id, phase="final_sync", progress_percent=55)
        for index, mapping in enumerate(transfer_mounts):
            receiver = destination_call(
                plan,
                "/peer/rsync/start",
                {
                    "job_id": job_id,
                    "destination_path": mapping["destination_path"],
                    "is_file": bool(mapping.get("is_file")),
                },
            )
            sync_ok = False
            try:
                def progress_final(byte_count: int, percent: int, idx=index) -> None:
                    overall = 55 + int(((idx + percent / 100) / max(1, len(transfer_mounts))) * 24)
                    update_job(job_id, bytes_transferred=byte_count, progress_percent=min(79, overall))

                run_rsync(
                    mapping["source"],
                    receiver,
                    get_peer(plan["destination_server_id"])["lan_ip"],
                    final_pass=True,
                    delete_destination=str(mapping.get("existing_policy") or "error") != "merge",
                    progress_callback=progress_final,
                    log_callback=lambda message: job_log(job_id, message),
                )
                sync_ok = True
            finally:
                destination_call(plan, "/peer/rsync/stop", {"job_id": job_id, "complete": sync_ok}, timeout=TRANSFER_TIMEOUT)

        if (client.inspect_container(source_id).get("State") or {}).get("Running"):
            raise AppError("Source restarted during transfer; refusing cutover", 409)
        update_job(job_id, phase="creating_destination", progress_percent=84)
        create_result = destination_call(
            plan,
            "/peer/container/create",
            {
                "job_id": job_id,
                "plan": plan,
                "source_inspect": source_inspect,
                "prepared_mounts": prepared_mounts,
            },
            timeout=120,
        )
        destination_container_id = create_result["container_id"]
        update_job(job_id, destination_container_id=destination_container_id)
        job_log(job_id, f"Destination container created: {destination_container_id[:12]}")

        update_job(job_id, phase="template", progress_percent=90)
        template_xml = rewrite_unraid_template(
            (plan.get("template") or {}).get("xml"),
            plan,
            prepared_mounts,
        )
        template_result = destination_call(
            plan,
            "/peer/template/save",
            {"container_name": plan["destination_name"], "xml": template_xml},
        )
        update_job(job_id, destination_template=template_result.get("filename"))

        update_job(job_id, phase="validating", progress_percent=94)
        validation = wait_for_destination_health(plan, destination_container_id)
        job_log(job_id, f"Destination validation passed; state={validation.get('status')}")

        if (client.inspect_container(source_id).get("State") or {}).get("Running"):
            raise AppError("Source restarted before commit; refusing cutover", 409)
        update_job(job_id, commit_attempted=True)
        commit_attempted = True
        result = destination_call(plan, "/peer/job/commit", {"job_id": job_id})
        if not result.get("ok"):
            raise AppError("Destination commit was not confirmed", 409)
        if not plan.get("keep_source_container", True):
            try:
                update_job(job_id, phase="source_cleanup", progress_percent=97)
                client.remove_container(source_id)
                job_log(job_id, "Source container definition removed; source files were retained")
            except Exception as exc:
                job_log(job_id, f"Migration committed; source cleanup failed: {exc}")

        update_job(
            job_id,
            status="completed",
            phase="completed",
            progress_percent=100,
            completed_at=utc_now(),
            validation=validation,
        )
        job_log(job_id, "Migration completed successfully")
    except Exception as exc:
        LOG.exception("Migration failed: %s", job_id)
        cleanup_confirmed = False
        if not commit_attempted:
            try:
                result = destination_call(plan, "/peer/job/cleanup", {"job_id": job_id}, timeout=TRANSFER_TIMEOUT)
                cleanup_confirmed = bool(result.get("ok"))
                if not cleanup_confirmed:
                    job_log(job_id, f"Destination cleanup incomplete: {result.get('errors')}")
            except Exception as cleanup_exc:
                job_log(job_id, f"Destination cleanup unconfirmed: {cleanup_exc}")
        recovery_required = commit_attempted or not cleanup_confirmed
        if cleanup_confirmed:
            cleanup_destination_image(job_id, plan)
            latest = load_job(job_id)
            if latest.get("source_stop_intent"):
                try:
                    if plan.get("restart_source_on_failure", True):
                        client.set_restart_policy(source_id, latest.get("source_restart_policy") or {"Name": "no"})
                        if source_was_running:
                            client.start_container(source_id)
                except Exception as restart_exc:
                    recovery_required = True
                    job_log(job_id, f"Source recovery failed: {restart_exc}")
        if recovery_required:
            job_log(job_id, "Manual recovery required; source was not automatically restarted while destination state was uncertain")
        update_job(job_id, status="recovery_required" if recovery_required else "failed",
                   phase="recovery_required" if recovery_required else "failed",
                   error=str(exc), completed_at=utc_now())
        job_log(job_id, f"Migration failed: {exc}")


def start_local_migration(plan: dict[str, Any]) -> dict[str, Any]:
    state = load_state()
    local_id = state["server_id"]
    if plan.get("source_server_id") != local_id:
        raise AppError("This agent is not the selected source server", 400)
    if plan.get("destination_server_id") == local_id:
        raise AppError("Source and destination must be different servers", 400)
    if not state.get("lan_ip"):
        raise AppError("Configure the source server LAN IP before migrating", 409)
    validate_ipv4(str(state["lan_ip"]), field="Source server LAN IP")
    destination_id = str(plan.get("destination_server_id") or "")
    destination_peer = get_peer(destination_id)
    if not destination_peer.get("lan_ip"):
        raise AppError("The destination server LAN IP is not configured", 409)
    validate_ipv4(str(destination_peer["lan_ip"]), field="Destination server LAN IP")
    destination_status = signed_peer_json(destination_id, "/peer/status", "GET", None, timeout=max(10, PEER_TIMEOUT))
    if int(destination_status.get("migration_protocol_version") or 0) != MIGRATION_PROTOCOL_VERSION:
        raise AppError(
            "The destination migration agent is not compatible with this release. "
            "Install the same updated edition on both Unraid servers before starting another job.",
            409,
        )
    if plan.get("image_mode", "pull_source") not in {
        "pull_source", "pull_configured", "pull_latest", "pull_stable",
        "pull_custom", "existing", "transfer",
    }:
        raise AppError("Unsupported image handling mode", 400)
    plan["source_image"] = str(plan.get("source_image") or plan.get("image") or "").strip()
    plan["source_image_id"] = str(plan.get("source_image_id") or "").strip()
    plan["destination_image"] = destination_image_reference(plan)
    if not str(plan.get("destination_name") or "").strip():
        raise AppError("Destination container name is required", 400)

    # Prevent duplicate active jobs caused by double-clicks, multiple tabs, or
    # repeated API submissions. This is especially important because each job
    # can pull/load an image and stop the source container.
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("This server is already participating in a migration or needs recovery", 409)
        job = create_job(plan)
    thread = threading.Thread(target=migration_worker, args=(job["id"],), daemon=True, name=f"migration-{job['id'][:8]}")
    JOB_THREADS[job["id"]] = thread
    thread.start()
    return job


def rollback_job(job_id: str) -> dict[str, Any]:
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("Server has another active migration or needs recovery", 409)
        return _rollback_job_locked(job_id)


def _rollback_job_locked(job_id: str) -> dict[str, Any]:
    job = load_job(job_id)
    plan = {**job["plan"], "_job_id": job_id}
    if job.get("status") != "completed":
        raise AppError("Only a completed migration can be rolled back", 409)
    if not plan.get("keep_source_container", True):
        raise AppError("The source container definition was removed, so automatic rollback is unavailable", 409)
    destination_id = job.get("destination_container_id")
    if not destination_id:
        raise AppError("Destination container identity is unavailable", 409)
    result = destination_call(plan, "/peer/container/action", {"container_id": destination_id, "action": "stop"})
    if not result.get("ok"):
        raise AppError("Destination stop was not confirmed; source remains stopped", 409)
    client = DockerClient()
    client.set_restart_policy(plan["container_id"], job.get("source_restart_policy") or {"Name": "no"})
    client.start_container(plan["container_id"])
    job_log(job_id, "Rollback performed: destination stopped and source restarted")
    return update_job(job_id, status="rolled_back", phase="rolled_back", completed_at=utc_now())


# ---------- persistent destination transaction ----------

def transaction_path(job_id: str) -> Path:
    try:
        if str(uuid.UUID(job_id)) != job_id:
            raise ValueError()
    except (ValueError, AttributeError):
        raise AppError("Invalid migration transaction ID", 400)
    return DATA_DIR / "transactions" / job_id / "journal.json"


def read_transaction(job_id: str) -> dict[str, Any] | None:
    path = transaction_path(job_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_transaction(tx: dict[str, Any]) -> None:
    path = transaction_path(tx["job_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    atomic_write_json(path, tx)


def active_destination_transaction() -> bool:
    if remote_backup_active():
        return True
    for path in (DATA_DIR / "transactions").glob("*/journal.json"):
        tx = json.loads(path.read_text(encoding="utf-8"))
        if tx["status"] not in {"committed", "aborted", "rolled_back"}:
            return True
    return False


def active_source_job(include_backup_recovery=True) -> bool:
    if backup_active(include_recovery=include_backup_recovery):
        return True
    if any(job.get("status") in {"queued", "running", "recovery_required"} for job in list_jobs()):
        return True
    for path in JOBS_DIR.glob("*.json"):
        if json.loads(path.read_text(encoding="utf-8")).get("status") in {"queued", "running", "recovery_required"}:
            return True
    return False


def reserve_destination(job_id: str, peer_id: str) -> dict[str, Any]:
    existing = read_transaction(job_id)
    if existing:
        if existing["peer_id"] != peer_id or existing["status"] != "reserved":
            raise AppError("Migration reservation is no longer available", 409)
        return existing
    if active_destination_transaction() or active_source_job():
        raise AppError("This server is already participating in a migration", 409)
    tx = {"job_id": job_id, "peer_id": peer_id, "status": "reserved",
          "storage": [], "container": None, "template": None}
    write_transaction(tx)
    return tx


def copy_snapshot(source: Path, target: Path) -> None:
    if source.is_symlink() or not (source.is_file() or source.is_dir()):
        raise AppError(f"Unsupported backup path: {source}", 409)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        args = [str(source) + "/", str(target) + "/"]
    else:
        args = [str(source), str(target)]
    subprocess.run(["rsync", "-aHAX", "--numeric-ids", "--fsync", "--"] + args,
                   check=True, timeout=TRANSFER_TIMEOUT)


def paths_overlap(a: Path, b: Path) -> bool:
    if a == b or a.is_relative_to(b) or b.is_relative_to(a):
        return True
    # Unraid user shares and physical disk/pool paths can alias the same files.
    mount_root = HOST_PREFIX / "mnt"
    if a.is_relative_to(mount_root) and b.is_relative_to(mount_root):
        ap = a.relative_to(mount_root).parts
        bp = b.relative_to(mount_root).parts
        if len(ap) > 1 and len(bp) > 1 and ap[0] != bp[0]:
            aa, bb = ap[1:], bp[1:]
            return aa[:len(bb)] == bb or bb[:len(aa)] == aa
    return False


def inspect_destination_storage(plan, client, existing):
    existing_id = str((existing or {}).get("Id") or "") if plan.get("destination_name_policy") == "replace" and plan.get("destination_name_replace_confirmed") else ""
    if existing_id and (is_self_container(existing_id) or agent_inspect(client.inspect_container(existing_id))):
        raise AppError("Cannot replace the migration agent", 409)
    paths = []
    entries = []
    for group in storage_groups(plan):
        mapping = group[0]
        if mapping.get("existing_policy") == "skip":
            continue
        if mapping.get("type") == "volume":
            volume = client.inspect_volume(str(mapping["destination_volume"]))
            if volume is None:
                entries.append({"volume": str(mapping["destination_volume"]), "new_volume": True})
                continue
            path = str(volume["Mountpoint"])
            if volume.get("Driver", "local") != "local" or volume.get("Options"):
                raise AppError("Nonstandard destination volume cannot be safely backed up", 409)
        elif mapping.get("type") == "bind":
            path = str(mapping["destination_path"])
        else:
            continue
        local = host_to_local(path)
        assert_no_nested_mounts(local)
        for child in group[1:]:
            if child.get("type")=="bind":
                nested=host_to_local(str(child["destination_path"]))
                assert_no_nested_mounts(nested)
                if nested.exists() and (not (nested.is_file() or nested.is_dir()) or nested.is_file()!=bool(child.get("is_file"))):
                    raise AppError("Nested destination file/directory type differs from source",409)
        if local.exists() and local.is_file() != bool(mapping.get("is_file")):
            raise AppError("Destination file/directory type differs from source", 409)
        if any(paths_overlap(local, other) for other in paths):
            raise AppError("Overlapping destination storage paths are not safe", 409)
        paths.append(local)
        if local.exists() and not (local.is_dir() or local.is_file()):
            raise AppError("Destination must be a regular file or directory", 409)
        entries.append({"path": path, "exists": local.exists(),
                              "is_file": local.is_file(), "ready": False})
    for item in client.containers():
        cid = str(item.get("Id") or "")
        if cid == existing_id:
            continue
        inspect = client.inspect_container(cid)
        for mount in inspect.get("Mounts") or []:
            source = str(mount.get("Source") or "")
            target = str(mount.get("Destination") or "")
            if (is_self_container(cid) or agent_inspect(inspect)) and (source, target) in {("/mnt", "/host/mnt"), ("/var/lib/docker/volumes", "/host/var/lib/docker/volumes")}:
                # These are the agent's broad storage access mounts, not application data.
                continue
            if source.startswith("/") and any(paths_overlap(HOST_PREFIX / source.lstrip("/"), p) for p in paths):
                raise AppError(f"Destination storage conflict: {container_summary(item)['name']} mounts {source} -> {target}; conflicts with {next(p for p in paths if paths_overlap(HOST_PREFIX / source.lstrip('/'), p))}", 409)
    destination_template_path(str(plan.get("destination_name") or plan.get("container_name") or ""))
    return entries


def backup_destination(tx: dict[str, Any], plan: dict[str, Any]) -> None:
    if tx["status"] != "reserved":
        raise AppError("Destination transaction has already been prepared", 409)
    client = DockerClient()
    existing = find_container_by_name(str(plan.get("destination_name") or ""))
    existing_id = str((existing or {}).get("Id") or "")
    tx["storage"] = inspect_destination_storage(plan, client, existing)
    if existing_id:
        if is_self_container(existing_id):
            raise AppError("Cannot replace the migration agent", 409)
        if plan.get("destination_name_policy") != "replace" or not plan.get("destination_name_replace_confirmed"):
            raise AppError("Destination container replacement was not confirmed", 409)
        inspect = client.inspect_container(existing_id)
        tx["container"] = {"id": existing_id, "name": str(plan["destination_name"]),
                           "backup_name": "vfe-backup-" + tx["job_id"],
                           "running": bool((inspect.get("State") or {}).get("Running")),
                           "restart_policy": (inspect.get("HostConfig") or {}).get("RestartPolicy") or {"Name": "no"}}
    tx["destination_name"] = str(plan["destination_name"])
    tx["status"] = "backing_up"
    write_transaction(tx)
    if tx["container"]:
        old = tx["container"]
        client.set_restart_policy(old["id"], {"Name": "no", "MaximumRetryCount": 0})
        if old["running"]:
            client.stop_container(old["id"])
        client.rename_container(old["id"], old["backup_name"])
    backup_dir = transaction_path(tx["job_id"]).parent
    for i, entry in enumerate(tx["storage"]):
        if entry.get("new_volume"):
            continue
        if entry["exists"]:
            snapshot = backup_dir / ("storage-" + str(i))
            copy_snapshot(host_to_local(entry["path"]), snapshot)
            entry["snapshot"] = str(snapshot)
        entry["ready"] = True
        write_transaction(tx)
    template = destination_template_path(str(plan["destination_name"]))
    tx["template"] = {"name": str(plan["destination_name"]), "exists": template.exists()}
    if template.exists():
        snapshot = backup_dir / "template.xml"
        copy_snapshot(template, snapshot)
        tx["template"]["snapshot"] = str(snapshot)
    # No storage writes until every backup is complete and the journal is persisted.
    tx["status"] = "prepared"
    write_transaction(tx)


def restore_destination(tx: dict[str, Any]) -> None:
    if tx.get("restore_storage") or tx["status"] == "prepared":
        tx["restore_storage"] = True
        write_transaction(tx)
        for entry in reversed(tx["storage"]):
            if entry.get("restored"):
                continue
            if entry.get("new_volume"):
                client = DockerClient()
                volume = client.inspect_volume(entry["volume"])
                if volume:
                    if (volume.get("Labels") or {}).get("com.unraid.migrator.job_id") != tx["job_id"]:
                        raise AppError("Refusing to remove a volume not owned by this migration", 409)
                    if not client.remove_volume(entry["volume"]):
                        raise AppError("Could not remove migration-created volume", 409)
            elif entry.get("ready"):
                local = host_to_local(entry["path"])
                assert_no_nested_mounts(local)
                if local.is_file():
                    local.unlink()
                elif local.is_dir():
                    if entry["exists"] and not entry["is_file"]:
                        clear_destination_path(entry["path"])
                    else:
                        shutil.rmtree(local)
                if entry["exists"]:
                    copy_snapshot(Path(entry["snapshot"]), local)
            entry["restored"] = True
            write_transaction(tx)
        template = tx.get("template")
        if template:
            target = destination_template_path(template["name"])
            if template["exists"]:
                save_unraid_template(template["name"], Path(template["snapshot"]).read_text(encoding="utf-8"))
            else:
                target.unlink(missing_ok=True)
    if tx.get("container"):
        old = tx["container"]
        client = DockerClient()
        inspect = client.inspect_container(old["id"])
        if str(inspect.get("Name") or "").lstrip("/") != old["name"]:
            client.rename_container(old["id"], old["name"])
        client.set_restart_policy(old["id"], old["restart_policy"])
        if old["running"]:
            client.start_container(old["id"])
    tx["status"] = "aborted"
    write_transaction(tx)


def wait_for_destination_health(plan: dict[str, Any], container_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    stable_since = None
    while time.monotonic() < deadline:
        result = destination_call(plan, "/peer/container/validate", {"container_id": container_id})
        if not result.get("running") or result.get("health") == "unhealthy":
            raise AppError("Destination container is not running or is unhealthy", 500)
        if int(result.get("restart_count") or 0) > 0:
            raise AppError("Destination container restarted during validation", 500)
        if result.get("health") in {None, "", "healthy"}:
            stable_since = stable_since if stable_since is not None else time.monotonic()
            if time.monotonic() - stable_since >= HEALTH_STABLE_SECONDS:
                return result
        else:
            stable_since = None
        time.sleep(2)
    raise AppError("Destination did not become healthy within the configured timeout", 504)


# ---------- backup foundation (0.0.3 beta) ----------
# Archives contain private Docker configuration. Never expose them as static files.
def backup_root():
    return DATA_DIR / "backup-jobs"


def backup_active(include_recovery=True):
    for p in backup_root().glob("*.json"):
        job=json.loads(p.read_text())
        if job.get("status") in {"queued", "running"} or (job.get("status")=="recovery_required" and (include_recovery or job.get("type")=="restore")):
            return True
    return False


def backup_records():
    result = []
    for p in backup_root().glob("*.json"):
        result.append(json.loads(p.read_text()))
    return sorted(result, key=lambda x: x["created_at"], reverse=True)


def clear_backup_operation_logs():
    # Keep internal records: retention ownership, recovery and audit metadata
    # must not disappear when clearing the user-facing operation list.
    with MIGRATION_START_LOCK:
        if backup_active() or active_destination_transaction():
            raise AppError("Wait for active operations or resolve recovery before clearing logs",409)
        cleared=0
        for job in backup_records():
            if job.get("status") in {"completed","completed_with_errors","failed","rolled_back"} and not job.get("runtime") and not job.get("history_hidden"):
                job["history_hidden"]=True
                job.pop("events",None)
                backup_save(job)
                cleared+=1
        return {"cleared":cleared}


def backup_progress(job,phase,detail="",done=None,total=None):
    job["phase"]=phase
    job["detail"]=detail
    job["units_done"]=done
    job["units_total"]=total
    backup_save(job)


def backup_save(job):
    backup_root().mkdir(parents=True, exist_ok=True)
    os.chmod(backup_root(), 0o700)
    job["updated_at"]=utc_now()
    if not job.get("history_hidden"):
        events=job.setdefault("events",[])
        event={"phase":job.get("phase","queued"),"detail":job.get("detail",""),"status":job.get("status","queued")}
        if not events or any(events[-1].get(k)!=v for k,v in event.items()):
            events.append({**event,"at":job["updated_at"]})
            job["events"]=events[-5000:]
    atomic_write_json(backup_root() / (job["id"] + ".json"), job)


def backup_runtime_dependency(mount):
    if mount.get("Type") != "bind":
        return None
    source = mount.get("Source")
    target = mount.get("Destination")
    # Exact allowlist: never make arbitrary system paths eligible for archives.
    if source == "/lib/modules" and target == "/lib/modules":
        return {"source":source,"target":target,"kind":"kernel_modules","archive":False,"restore_mode":"ro"}
    if source == "/var/run/docker.sock" and target == "/var/run/docker.sock":
        return {"source":source,"target":target,"kind":"docker_socket","archive":False,"restore_mode":mount.get("Mode") or ("rw" if mount.get("RW",True) else "ro")}
    return None


def validate_backup_runtime_dependency(dependency):
    if dependency["kind"] == "kernel_modules":
        local = HOST_PREFIX / "lib/modules"
        if not local.is_dir() or local.is_symlink() or not (local / os.uname().release).is_dir():
            raise AppError("Host kernel modules unavailable for the running kernel. Add a read-only /lib/modules to /host/lib/modules mapping to this beta agent and retry.",409)
    elif dependency["kind"] == "docker_socket":
        if not stat.S_ISSOCK(Path("/var/run/docker.sock").stat().st_mode):
            raise AppError("Destination Docker socket is unavailable",409)


def backup_dependency_order(inventory, selected):
    by_id = {info["Id"]: info for info in inventory}
    selected = set(selected)
    edges = {}
    for cid, info in by_id.items():
        mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        if not mode.startswith("container:"):
            continue
        ref = mode.split(":",1)[1].lstrip("/")
        matches = [key for key, candidate in by_id.items() if ref and (key==ref or key.startswith(ref) or str(candidate.get("Name") or "").lstrip("/")==ref)]
        if len(matches)!=1:
            if cid in selected:
                raise AppError("Cannot resolve network provider for "+str(info.get("Name")),409)
            continue
        edges[cid]=matches[0]
    def name(cid):
        return str(by_id[cid].get("Name") or cid).lstrip("/")
    for child,provider in edges.items():
        if (child in selected)!=(provider in selected):
            raise AppError("Select the complete VPN network group: "+name(child)+" depends on "+name(provider),409)
        if child in selected and (by_id[child].get("State") or {}).get("Running") and not (by_id[provider].get("State") or {}).get("Running"):
            raise AppError("Running dependent has a stopped provider: "+name(child),409)
    ordered=[]
    visiting=set()
    visited=set()
    def visit(cid):
        if cid in visiting:
            raise AppError("Circular Docker network dependency",409)
        if cid in visited:
            return
        visiting.add(cid)
        if cid in edges:
            visit(edges[cid])
        visiting.remove(cid)
        visited.add(cid)
        ordered.append(cid)
    for cid in sorted(selected):
        if cid not in by_id:
            raise AppError("Selected container no longer exists",409)
        visit(cid)
    return ordered,{cid:edges[cid] for cid in selected if cid in edges}


def compose_identity(info):
    labels=(info.get("Config") or {}).get("Labels") or {}
    project=labels.get("com.docker.compose.project")
    if not project:
        return None
    service=labels.get("com.docker.compose.service")
    config_hash=labels.get("com.docker.compose.config-hash")
    if not service or not config_hash or labels.get("com.docker.compose.oneoff","false").lower()!="false" or labels.get("com.docker.compose.depends_on"):
        raise AppError("Compose service identity or dependencies are unsupported",409)
    return (project,service,config_hash)


def validate_single_compose_service(info,inventory):
    identity=compose_identity(info)
    if identity:
        peers=[x for x in inventory if (((x.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project"))==identity[0]]
        if len(peers)!=1 or peers[0].get("Id")!=info.get("Id"):
            raise AppError("Only single-container Compose projects are supported",409)
        if (info.get("State") or {}).get("Running"):
            raise AppError("Stop the Compose service and suspend external orchestration before backup or restore",409)
        if str((info.get("HostConfig") or {}).get("NetworkMode") or "").startswith("container:"):
            raise AppError("Compose shared network namespace is unsupported",409)
    return identity


def backup_plan(payload):
    client = DockerClient()
    ids = payload.get("container_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 100 or len(set(ids)) != len(ids):
        raise AppError("Select one or more distinct containers", 400)
    destination = str(payload.get("path") or "")
    root = host_to_local(destination)
    if not destination.startswith("/mnt/") or root.is_symlink():
        raise AppError("Backup destination must be a dedicated Unraid storage directory", 409)
    if root.exists() and not root.is_dir():
        raise AppError("Backup destination must be a directory", 409)
    if root.is_relative_to(DATA_DIR.resolve()):
        raise AppError("Backup destination cannot be inside agent state", 409)
    plans = []
    selected_info = []
    for cid in ids:
        if not isinstance(cid,str) or not CONTAINER_ID_RE.fullmatch(cid):
            raise AppError("Invalid container ID",400)
        selected_info.append(client.inspect_container(cid))
    selected = {info["Id"] for info in selected_info}
    if len(selected)!=len(ids):
        raise AppError("Duplicate selected container identity",400)
    inventory = {info["Id"]:info for info in selected_info}
    for other in client.containers():
        cid=other["Id"]
        if cid not in inventory:
            inventory[cid]=client.inspect_container(cid)
    ordered, dependencies = backup_dependency_order(list(inventory.values()),selected)
    for cid in ordered:
        if not isinstance(cid, str) or not CONTAINER_ID_RE.fullmatch(cid):
            raise AppError("Invalid container ID", 400)
        info = inventory[cid]
        if is_self_container(cid) or agent_inspect(info):
            raise AppError("Cannot back up a migration agent as a workload", 409)
        mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        labels = (info.get("Config") or {}).get("Labels") or {}
        if labels.get("com.docker.compose.project"):
            validate_single_compose_service(info,list(inventory.values()))
        host=info.get("HostConfig") or {}
        if host.get("AutoRemove") or host.get("Links") or host.get("VolumesFrom"):
            raise AppError("Unsupported automatic removal or legacy container dependency",409)
        name = str(info.get("Name") or cid).lstrip("/")
        items = []
        runtime_dependencies = []
        for mount in info.get("Mounts") or []:
            source = str(mount.get("Source") or "")
            dependency=backup_runtime_dependency(mount)
            if dependency:
                runtime_dependencies.append(dependency)
                continue
            if mount.get("Type") == "tmpfs":
                continue
            if mount.get("Type") not in {"bind", "volume"}:
                raise AppError(f"Unsupported mount on {name}: {source}", 409)
            local = host_to_local(source)
            assert_no_nested_mounts(local)
            if not (local.is_dir() or local.is_file()):
                raise AppError(f"Missing or unsupported backup source: {source}", 409)
            if paths_overlap(root, local):
                raise AppError(f"Backup destination overlaps source {source}", 409)
            if mount.get("Type") == "volume":
                volume = client.inspect_volume(mount.get("Name"))
                if not volume or volume.get("Driver") != "local" or volume.get("Options"):
                    raise AppError("Nonstandard Docker volume is not supported", 409)
            items.append({"source": source, "target": mount.get("Destination"), "type": mount.get("Type"), "volume": mount.get("Name"), "mode": mount.get("Mode")})
        plans.append({"id": cid, "name": name, "mounts": items, "runtime_dependencies":runtime_dependencies, "network_provider":dependencies.get(cid), "inspect": info, "running": bool((info.get("State") or {}).get("Running")), "restart": (info.get("HostConfig") or {}).get("RestartPolicy") or {"Name":"no"}})
    for other in client.containers():
        cid = other.get("Id")
        if cid in selected:
            continue
        info = client.inspect_container(cid)
        mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        if mode.startswith("container:") and any(mode.split(":", 1)[1] in {p["id"], p["name"], p["id"][:12]} for p in plans):
            raise AppError("A dependent container shares the selected network namespace", 409)
        if not (info.get("State") or {}).get("Running"):
            continue
        for mount in info.get("Mounts") or []:
            source = str(mount.get("Source") or "")
            target = mount.get("Destination")
            if agent_inspect(info) and (source,target) in {("/mnt","/host/mnt"),("/var/lib/docker/volumes","/host/var/lib/docker/volumes")}:
                continue
            if source.startswith("/") and any(paths_overlap(HOST_PREFIX / source.lstrip("/"), host_to_local(m["source"])) for p in plans for m in p["mounts"]):
                raise AppError(f"Running container {container_summary(other)['name']} shares backup storage {source}", 409)
    return root, plans


def backup_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def backup_recovery_groups(entries):
    """Keep provider/dependent and known shared-storage components together."""
    groups = {e["id"]: {e["id"]} for e in entries}
    def merge(a,b):
        joined=groups[a]|groups[b]
        for cid in joined:
            groups[cid]=joined
    seen={}
    for e in entries:
        provider=e.get("network_provider")
        if provider in groups:
            merge(e["id"],provider)
        key=e.get("recovery_group")
        if key is not None:
            if key in seen:
                merge(e["id"],seen[key])
            else:
                seen[key]=e["id"]
    result={}
    for e in entries:
        result.setdefault(min(groups[e["id"]]),[]).append(e)
    return list(result.values())


def backup_recover_group(entries, report):
    client = DockerClient()
    errors = []
    warnings = []
    failed=set()
    unhealthy=set()
    for entry in entries:
        cid = entry["id"]
        label = f"{entry.get('name',cid)} ({cid})"
        report(cid,"Recovering "+label,False)
        try:
            provider=entry.get("network_provider")
            state=client.inspect_container(cid).get("State") or {}
            if entry["running"]:
                if provider:
                    provider_state=client.inspect_container(provider).get("State") or {}
                    if provider in failed or not provider_state.get("Running"):
                        raise AppError("Network provider did not recover; dependent remains fenced",409)
                    if not state.get("Running") and (provider in unhealthy or (provider_state.get("Health") or {}).get("Status") not in {None,"healthy"}):
                        raise AppError("Network provider is unhealthy; stopped dependent remains fenced",409)
                if not state.get("Running"):
                    client.start_container(cid)
                started=time.monotonic()
                deadline=started+HEALTH_TIMEOUT
                next_report=started
                while time.monotonic()<deadline:
                    state=client.inspect_container(cid).get("State") or {}
                    if state.get("Running") and (state.get("Health") or {}).get("Status") in {None,"healthy"}:
                        break
                    now=time.monotonic()
                    if now>=next_report:
                        report(cid,f"Waiting for {label}: {max(0,int(deadline-now))}s remaining (health: {(state.get('Health') or {}).get('Status','none')})",False)
                        next_report=now+10
                    time.sleep(min(2,max(0,deadline-time.monotonic())))
                else:
                    state=client.inspect_container(cid).get("State") or {}
                    if not state.get("Running"):
                        raise AppError("Container did not recover running state",500)
                    if (state.get("Health") or {}).get("Status") not in {None,"healthy"}:
                        unhealthy.add(cid)
                        warnings.append(label+": running but health check did not recover before timeout")
            elif state.get("Running"):
                client.stop_container(cid)
                if (client.inspect_container(cid).get("State") or {}).get("Running"):
                    raise AppError("Originally stopped container is still running",409)
            client.set_restart_policy(cid, entry["restart"])
            if bool((client.inspect_container(cid).get("State") or {}).get("Running")) != bool(entry["running"]):
                raise AppError("Original running state changed during recovery",409)
            report(cid,("Health warning: " if cid in unhealthy else "Runtime restored: ")+label,True)
        except Exception as exc:
            failed.add(cid)
            errors.append(label+": "+str(exc))
            report(cid,"Recovery failed: "+label+": "+str(exc),True)
    return errors,warnings


def backup_recover_runtime(job):
    # Only the coordinator writes job state. Workers use independent Docker clients.
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue, Empty
    entries=job.get("runtime", [])
    if not entries:
        job["recovery_warnings"]=[]
        return []
    groups=backup_recovery_groups(entries)
    events=Queue()
    errors=[]
    warnings=[]
    completed=set()
    pending={}
    phase=job.get("phase") if job.get("phase") in {"restarting","recovering"} else "recovering"
    def report(cid,message,done):
        events.put((cid,message,done))
    def process(event):
        cid,message,done=event
        if done:
            completed.add(cid)
            pending.pop(cid,None)
        else:
            pending[cid]=message
        job["recovery_pending"]=list(pending.values())
        backup_progress(job,phase,message,len(completed),len(entries))
    with ThreadPoolExecutor(max_workers=min(4,len(groups))) as pool:
        futures=[pool.submit(backup_recover_group,group,report) for group in groups]
        while not all(f.done() for f in futures):
            try:
                process(events.get(timeout=1))
            except Empty:
                pass
        while not events.empty():
            process(events.get_nowait())
        for future in futures:
            try:
                group_errors,group_warnings=future.result()
                errors.extend(group_errors)
                warnings.extend(group_warnings)
            except Exception as exc:
                errors.append("Recovery group failed: "+str(exc))
    job.pop("recovery_pending",None)
    job["recovery_warnings"]=warnings
    return errors


def backup_component(value):
    value = str(value)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}",value) or value in {".",".."}:
        return safe_name(value)[:100] + "-" + hashlib.sha256(value.encode()).hexdigest()[:10]
    return value


def safe_backup_child(parent, name):
    if not isinstance(name,str) or Path(name).name != name or name in {".",".."}:
        raise AppError("Invalid backup component",400)
    result = parent / name
    if result.is_symlink():
        raise AppError("Symlinked backup paths are forbidden",409)
    return result


def backup_server_dir(root, server):
    # A server's visible folder must be its name, never an ID-suffixed alias.
    # Keep the ownership marker: same-name servers must not mix archives.
    name=server.get("server_name")
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}",name) or name in {".",".."}:
        raise AppError("Choose a filesystem-safe server name in Settings before backing up",409)
    path=safe_backup_child(root,name)
    path.mkdir(mode=0o700,exist_ok=True)
    if not path.is_dir():
        raise AppError("Backup server path is not a directory: "+name,409)
    marker=safe_backup_child(path,".vfe-server.json")
    identity={"server_id":server["server_id"],"server_name":name}
    if marker.exists():
        try:
            existing=json.loads(marker.read_text())
        except (OSError,ValueError) as exc:
            raise AppError("Unreadable backup server identity: "+name,409) from exc
        if isinstance(existing,dict) and existing.get("server_id")==identity["server_id"]:
            return path
        raise AppError("Backup folder "+name+" belongs to a different server identity. Preserve existing archives and resolve the identity conflict before retrying; no suffix will be created.",409)
    if any(path.iterdir()):
        raise AppError("Backup folder "+name+" already contains data without a verified server identity. Review it before retrying; no suffix will be created.",409)
    # Exclusive creation prevents concurrent agents claiming the same empty folder.
    try:
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(identity,stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        raise AppError("Backup folder identity changed concurrently; retry after review",409) from exc
    return path


def verify_backup_folder(folder):
    marker = safe_backup_child(folder,"manifest.json")
    manifest = json.loads(marker.read_text())
    if manifest.get("format") != "vfe-docker-backup" or manifest.get("schema") != 2:
        raise AppError("Unsupported backup manifest",409)
    files = manifest.get("files")
    if not isinstance(files,list) or not files:
        raise AppError("Empty backup manifest",409)
    names = set()
    for item in files:
        relative = Path(item["name"])
        if relative.is_absolute() or ".." in relative.parts or str(relative) in names:
            raise AppError("Unsafe archive path",409)
        names.add(str(relative))
        file = folder
        for part in relative.parts:
            file = safe_backup_child(file,part)
        if not file.is_file() or file.stat().st_size != item["bytes"] or backup_digest(file) != item["sha256"]:
            raise AppError("Backup verification failed: "+str(relative),409)
    if "container.json" not in names:
        raise AppError("Container metadata missing",409)
    for mount in manifest.get("mounts",[]):
        if mount.get("archive") not in names:
            raise AppError("Mount archive missing",409)
    if manifest.get("image_archive") and manifest["image_archive"] not in names:
        raise AppError("Image archive missing",409)
    return manifest


def backup_catalog(path):
    root = host_to_local(path)
    if not path.startswith("/mnt/") or not root.is_dir():
        return []
    result = []
    for server in root.iterdir():
        if server.is_symlink() or not server.is_dir() or server.name.startswith("."):
            continue
        marker = server / ".vfe-server.json"
        if marker.is_symlink() or not marker.is_file():
            continue
        for container in server.iterdir():
            if container.is_symlink() or not container.is_dir() or container.name.startswith(("_",".")):
                continue
            for version in container.iterdir():
                if version.is_symlink() or not version.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-f]{8}",version.name):
                    continue
                manifest_file = version / "manifest.json"
                if manifest_file.is_symlink() or not manifest_file.is_file():
                    continue
                try:
                    m=json.loads(manifest_file.read_text())
                    if m.get("format")!="vfe-docker-backup" or m.get("schema")!=2:
                        continue
                    result.append({"id":m["backup_id"],"group_id":m["group_id"],"server_id":m["server_id"],"server_name":m["server_name"],"container_name":m["container_name"],"image":m.get("image"),"created_at":m["created_at"],"path":destination_host_path(version),"bytes":sum(int(x["bytes"]) for x in m["files"]),"pinned":m["backup_id"] in backup_pins()})
                except (OSError,ValueError,KeyError,TypeError):
                    continue
    return sorted(result,key=lambda x:x["created_at"],reverse=True)


def failed_backup_catalog(path):
    root=host_to_local(path)
    if not path.startswith("/mnt/") or not root.is_dir():
        return []
    results=[]
    for server in root.iterdir():
        if server.is_symlink() or not server.is_dir() or server.name.startswith("."):
            continue
        marker=server/".vfe-server.json"
        failed=server/"_failed_backups"
        if marker.is_symlink() or not marker.is_file() or failed.is_symlink() or not failed.is_dir():
            continue
        try:
            identity=json.loads(marker.read_text())
        except (OSError,ValueError):
            continue
        for folder in failed.iterdir():
            if folder.is_symlink() or not folder.is_dir() or not re.fullmatch(r"[0-9a-f-]{36}",folder.name):
                continue
            try:
                if str(uuid.UUID(folder.name))!=folder.name:
                    continue
                meta=safe_backup_child(folder,"FAILED.json")
                record=json.loads(meta.read_text())
                if record.get("format")!="vfe-failed-backup" or record.get("schema")!=1 or record.get("id")!=folder.name or record.get("server_id")!=identity.get("server_id"):
                    continue
                results.append({k:record.get(k) for k in ("id","job_id","server_id","server_name","container_name","created_at","phase","error","has_partial_data","protected_verified_data")} | {"path":destination_host_path(folder)})
            except (OSError,ValueError,TypeError,AppError):
                continue
    return sorted(results,key=lambda x:str(x.get("created_at") or ""),reverse=True)


def retain_failed_backup_members(job,server,server_dir,stage):
    # Only move known unpublished members from this job's private staging area.
    # A complete archive which failed publication is preserved, not deletable.
    published={v["container_name"] for v in job.get("versions",[])}
    for failure in job.get("member_failures",[]):
        name=failure["container_name"]
        if name in published or failure.get("failed_archive_id"):
            continue
        try:
            parent=safe_backup_child(server_dir,"_failed_backups")
            parent.mkdir(mode=0o700,exist_ok=True)
            fid=str(uuid.uuid4())
            folder=safe_backup_child(parent,fid)
            folder.mkdir(mode=0o700)
            source=safe_backup_child(stage,backup_component(name))
            partial=source.is_dir()
            protected=False
            if partial:
                try:
                    verify_backup_folder(source)
                    protected=True
                except Exception:
                    pass
                assert_no_nested_mounts(source)
            record={"format":"vfe-failed-backup","schema":1,"id":fid,"job_id":job["id"],"server_id":server["server_id"],"server_name":server["server_name"],"container_name":name,"created_at":utc_now(),"phase":failure["phase"],"error":failure["error"],"has_partial_data":partial,"protected_verified_data":protected}
            atomic_write_json(folder/"FAILED.json",record)
            if partial:
                source.rename(safe_backup_child(folder,"incomplete"))
            failure["failed_archive_id"]=fid
            backup_save(job)
        except Exception as exc:
            job.setdefault("failed_storage_warnings",[]).append(name+": "+str(exc))
            backup_save(job)


PURGE_BACKUP_ROOT = "/mnt/user/backups/docker"
PURGE_CONFIRMATION = "PURGE /mnt/user/backups/docker"


def purge_local_backups(payload):
    """Explicit destructive reset of the default local backup store only."""
    import fcntl
    if payload.get("confirmation") != PURGE_CONFIRMATION:
        raise AppError("Type the exact purge confirmation phrase",400)
    with MIGRATION_START_LOCK:
        if active_source_job(include_backup_recovery=False) or active_destination_transaction():
            raise AppError("Stop active operations and resolve restore/migration recovery before purging",409)
        with open("/host/var/lock/backup-unraid.lock","a") as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AppError("Another host backup operation is active",409) from exc
            root=host_to_local(PURGE_BACKUP_ROOT)
            if root.exists() and not root.is_dir():
                raise AppError("Backup root is not a directory",409)
            if paths_overlap(root.resolve(),DATA_DIR.resolve()):
                raise AppError("Backup root overlaps agent data",409)
            assert_no_nested_mounts(root)
            if not shutil.rmtree.avoids_symlink_attacks:
                raise AppError("Safe recursive deletion is unavailable",409)
            jobs=backup_records()
            # Cancel local pending retries BEFORE removing their source archives.
            # Preserve internal runtime journals and records for other storage roots.
            cleared=0
            removed_ids=set()
            for job in jobs:
                versions=job.get("versions",[])
                def in_scope(path):
                    return isinstance(path,str) and Path(path).is_relative_to(Path(PURGE_BACKUP_ROOT))
                affected=(job.get("backup_root")==PURGE_BACKUP_ROOT or in_scope(job.get("archive_path")) or any(in_scope(v.get("path")) for v in versions))
                if affected and job.get("type")!="restore":
                    removed_ids.update(v["id"] for v in versions if in_scope(v.get("path")) and v.get("id"))
                    job.update(remote_retry=False,remote_next_attempt=None)
                    if job.get("remote_status") in {"failed","unconfirmed","transferring"}:
                        job.update(remote_status="cancelled",remote_error="Local backup purge requested")
                    job["purge_requested"]=True
                job["history_hidden"]=True
                job.pop("events",None)
                backup_save(job)
                cleared+=1
            # Remove pins only for archives in this root; preserve pins elsewhere.
            if root.is_dir():
                for v in backup_catalog(PURGE_BACKUP_ROOT):
                    if v.get("id"):
                        removed_ids.add(v["id"])
            if removed_ids:
                atomic_write_json(pin_file(),sorted(backup_pins()-removed_ids))
            removed=0
            if root.is_dir():
                for child in root.iterdir():
                    # Unlink links themselves, never follow their targets.
                    if child.is_symlink() or not child.is_dir():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
                    removed+=1
            return {"ok":True,"root":PURGE_BACKUP_ROOT,"removed_entries":removed,"cleared_logs":cleared}


def delete_failed_backup(payload):
    # Separate namespace, separate endpoint, no successful backup IDs accepted.
    with MIGRATION_START_LOCK:
        if active_source_job(include_backup_recovery=False) or active_destination_transaction() or remote_backup_active():
            raise AppError("Wait for active operations or resolve restore recovery before deleting failed backups",409)
        if payload.get("confirmed") is not True:
            raise AppError("Failed backup deletion requires confirmation",400)
        root=str(payload.get("root") or "")
        matches=[v for v in failed_backup_catalog(root) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
        if len(matches)!=1:
            raise AppError("Failed backup not found",404)
        record=matches[0]
        folder=host_to_local(record["path"])
        if folder.parent.name!="_failed_backups" or record.get("protected_verified_data"):
            raise AppError("Verified unpublished data is protected; review manually",409)
        if not any(j.get("id")==record["job_id"] and (j.get("status") in {"failed","completed_with_errors","completed"} or (j.get("status")=="recovery_required" and j.get("type")!="restore" and not record.get("has_partial_data") and {p.name for p in folder.iterdir()}=={"FAILED.json"})) and any(f.get("failed_archive_id")==record["id"] for f in j.get("member_failures",[])) for j in backup_records()):
            raise AppError("Failed archive ownership or terminal operation not confirmed",409)
        assert_no_nested_mounts(folder)
        if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in folder.rglob("*")):
            raise AppError("Unexpected link or special file in failed backup",409)
        # Never delete a complete verified archive, even if a marker is wrong.
        for manifest in folder.rglob("manifest.json"):
            try:
                verify_backup_folder(manifest.parent)
            except Exception:
                continue
            raise AppError("Verified archive found in failed directory; refusing deletion",409)
        tombstone=safe_backup_child(folder.parent,".deleting-"+str(uuid.uuid4()))
        folder.rename(tombstone)
        shutil.rmtree(tombstone)
        return {"ok":True,"status":"deleted"}


def remote_restore_discovery(payload):
    # Read-only. Never return archived environment values or peer credentials.
    root=payload.get("root")
    if not isinstance(root,str) or not root.startswith("/mnt/"):
        raise AppError("Select a backup folder under /mnt",400)
    matches=[v for v in backup_catalog(root) if v["id"]==payload.get("id") and v["server_id"]==payload.get("origin_id")]
    result={"destination":public_server_info(),"status":"missing","copies":len(matches)}
    if len(matches)!=1:
        if matches:
            result["status"]="ambiguous"
        return result
    v=matches[0]
    folder=host_to_local(v["path"])
    manifest=verify_backup_folder(folder)
    digest=hashlib.sha256(safe_backup_child(folder,"manifest.json").read_bytes()).hexdigest()
    if digest!=payload.get("manifest_digest"):
        result["status"]="different_manifest"
        return result
    result.update(status="verified_copy",container_name=manifest["container_name"],existing=bool(find_container_by_name(manifest["container_name"])),networks=restore_network_options(DockerClient()))
    return result


def restore_options_response(payload):
    matches=[v for v in backup_catalog(str(payload.get("root") or "")) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
    if len(matches)!=1:
        raise AppError("Backup version not found",404)
    v=matches[0]
    folder=host_to_local(v["path"])
    manifest=verify_backup_folder(folder)
    info=json.loads(safe_backup_child(folder,"container.json").read_text())
    existing=find_container_by_name(v["container_name"])
    group_count=sum(x["group_id"]==v["group_id"] and x["server_id"]==v["server_id"] for x in backup_catalog(payload["root"]))
    host=info.get("HostConfig") or {}
    mode=host.get("NetworkMode","bridge")
    compose=bool(((info.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project"))
    dependent=mode.startswith("container:") or compose
    return {"destination":public_server_info(),"existing":bool(existing),"compose":compose,"template_socket":archived_socket_option(info,manifest,folder),"group_count":group_count,"source_network":mode,"source_networks":sorted(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys()),"network_selectable":not dependent and mode!="host" and len((info.get("NetworkSettings") or {}).get("Networks") or {})<=1,"networks":restore_network_options(DockerClient()),"dependent":dependent}


def restore_group_plan_response(payload):
    members=plan_group_restore(payload)
    comparison=group_restore_comparison(members)
    return {"comparison":comparison,"comparison_digest":restore_comparison_digest(comparison),"destination":public_server_info(),"origin_server_name":members[0][0]["server_name"],"containers":[m["container_name"] for m,_,_,_ in members],"runtime_dependencies":any(backup_runtime_dependency(mount) for _,_,info,_ in members for mount in info.get("Mounts",[]))}


def restore_plan_response(payload):
    version,folder,info,items=restore_plan(payload)
    comparison=restore_comparison(version,folder,info,items)
    return {"comparison":comparison,"comparison_digest":restore_comparison_digest(comparison),"destination":public_server_info(),"origin_server_name":version["server_name"],"container":info.get("_restore_target_name",version["container_name"]),"alternate":bool(info.get("_restore_alternate")),"replace_id":info.get("_restore_replace_id",""),"storage_map":info.get("_restore_storage_map",{}),"port_options":info.get("_restore_port_options",[]),"repository":info.get("_restore_repository",""),"network_selected":bool(info.get("_restore_network_id")),"network_attachments":info.get("_restore_networks",{}),"network_name":(info.get("HostConfig") or {}).get("NetworkMode"),"static_ipv4":info.get("_restore_ipv4",""),"network_driver":info.get("_restore_network_driver",""),"port_bindings":(info.get("HostConfig") or {}).get("PortBindings") or {},"existing_container_id":info.get("_restore_existing_id",""),"paths":[x["source"] for x in items],"existing_paths":[x["source"] for x in items if x["existed"] and not x.get("volume")],"running":bool((info.get("State") or {}).get("Running")),"recreate":bool(info.get("_restore_recreate")),"cross_server":bool(info.get("_restore_cross_server")),"socket":any(m.get("Source")=="/var/run/docker.sock" for m in info.get("Mounts",[])),"modules":any((backup_runtime_dependency(m) or {}).get("kind")=="kernel_modules" for m in info.get("Mounts",[]))}


def check_remote_restore_destination(payload):
    peer_id=payload.get("destination_server_id")
    if not isinstance(peer_id,str) or peer_id==load_state()["server_id"]:
        raise AppError("Select a paired remote destination",400)
    get_peer(peer_id)
    matches=[v for v in backup_catalog(str(payload.get("root") or "")) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
    if len(matches)!=1:
        raise AppError("Local backup version not found",404)
    v=matches[0]
    folder=host_to_local(v["path"])
    verify_backup_folder(folder)
    digest=hashlib.sha256(safe_backup_child(folder,"manifest.json").read_bytes()).hexdigest()
    result=signed_peer_json(peer_id,"/peer/restore/discovery","POST",{"root":payload.get("remote_root"),"id":v["id"],"origin_id":v["server_id"],"manifest_digest":digest},timeout=TRANSFER_TIMEOUT)
    if result.get("destination",{}).get("server_id")!=peer_id:
        raise AppError("Remote destination identity mismatch",409)
    return result


def remote_restore_plan_request(payload,execute=False):
    if payload.get("remote_confirmed") is not True:
        raise AppError("Confirm trusted LAN configuration review; environment values may be transmitted",400)
    if payload.get("route") not in ({"start"} if execute else {"options","plan","group-plan"}):
        raise AppError("Remote restoration execution is not enabled",400)
    peer_id=payload.get("destination_server_id")
    if not isinstance(peer_id,str) or peer_id==load_state()["server_id"]:
        raise AppError("Select a paired remote destination",400)
    get_peer(peer_id)
    matches=[v for v in backup_catalog(str(payload.get("root") or "")) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
    if len(matches)!=1:
        raise AppError("Local backup version not found",404)
    v=matches[0]
    folder=host_to_local(v["path"])
    verify_backup_folder(folder)
    spec={"root":payload.get("remote_root"),"id":v["id"],"origin_id":v["server_id"],"manifest_digest":backup_digest(folder/"manifest.json"),"destination_server_id":peer_id,"route":payload["route"],"configuration":payload.get("configuration",{})}
    if execute:
        spec["request_id"]=remote_restore_uuid(payload.get("request_id"))
    result=signed_peer_json(peer_id,"/peer/restore/start" if execute else "/peer/restore/plan-preview","POST",spec,timeout=TRANSFER_TIMEOUT)
    if result.get("destination",{}).get("server_id")!=peer_id:
        raise AppError("Remote destination identity mismatch",409)
    return result


def resolve_remote_restore_config(payload):
    if payload.get("destination_server_id")!=load_state()["server_id"]:
        raise AppError("Wrong restore destination",409)
    root=payload.get("root")
    if not isinstance(root,str) or not root.startswith("/mnt/"):
        raise AppError("Select a backup folder under /mnt",400)
    versions=backup_catalog(root)
    matches=[v for v in versions if v["id"]==payload.get("id") and v["server_id"]==payload.get("origin_id")]
    if len(matches)!=1:
        raise AppError("Remote backup missing or ambiguous",409)
    v=matches[0]
    folder=host_to_local(v["path"])
    verify_backup_folder(folder)
    if backup_digest(folder/"manifest.json")!=payload.get("manifest_digest"):
        raise AppError("Remote backup manifest differs",409)
    config=payload.get("configuration",{})
    if not isinstance(config,dict):
        raise AppError("Invalid remote configuration",400)
    # Destination chooses the archive path; caller cannot substitute a different backup.
    config={**config,"root":root,"id":v["id"],"path":v["path"]}
    return config


def remote_restore_plan_preview(payload):
    handlers={"options":restore_options_response,"plan":restore_plan_response,"group-plan":restore_group_plan_response}
    route=payload.get("route")
    if not isinstance(route,str) or route not in handlers:
        raise AppError("Invalid remote preview route",400)
    result=handlers[route](resolve_remote_restore_config(payload))
    result["preview_only"]=True
    return result


def remote_restore_uuid(value):
    try:
        if not isinstance(value,str) or str(uuid.UUID(value))!=value:
            raise ValueError()
    except ValueError:
        raise AppError("Invalid remote restore request ID",400)
    return value


def remote_restore_status_view(job):
    # No environment or raw Docker metadata in peer status.
    fields=("id","status","phase","detail","units_done","units_total","container_name","created_at","updated_at","configuration_reports","recovery_note")
    return {**{k:job[k] for k in fields if k in job},"destination":public_server_info(),"request_id":job["remote_request_id"]}


def remote_restore_find(peer_id,request_id):
    return next((j for j in backup_records() if j.get("remote_request_id")==request_id and j.get("remote_request_peer")==peer_id),None)


def remote_restore_start(payload,peer_id):
    request_id=remote_restore_uuid(payload.get("request_id"))
    if payload.get("destination_server_id")!=load_state()["server_id"] or payload.get("route")!="start":
        raise AppError("Invalid remote restore destination or method",409)
    digest=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    with MIGRATION_START_LOCK:
        previous=remote_restore_find(peer_id,request_id)
        if previous:
            if previous.get("remote_request_digest")!=digest:
                raise AppError("Remote request ID already used for different settings",409)
            return remote_restore_status_view(previous)
        config=resolve_remote_restore_config(payload)
        if config.get("confirmed") is not True or config.get("destination_server_id")!=payload["destination_server_id"] or config.get("cross_server_confirmed") is not True:
            raise AppError("Explicit destination and source fencing approval required",409)
        # Initial remote execution is non-destructive recreation only.
        if config.get("replace_container") or config.get("permanent_replace") or config.get("existing_storage_policy","preserve")!="preserve":
            raise AppError("Remote replacement and destructive cleanup require destination WebUI",409)
        _,_,info,items=restore_plan(config)
        if not info.get("_restore_recreate") or any(x["existed"] for x in items):
            raise AppError("Remote execution requires a new container and unused storage paths",409)
        if any(m.get("Source")=="/var/run/docker.sock" for m in info.get("Mounts",[])) and config.get("socket_confirmed") is not True:
            raise AppError("Confirm Docker socket access",409)
        if any((backup_runtime_dependency(m) or {}).get("kind")=="kernel_modules" for m in info.get("Mounts",[])) and config.get("modules_confirmed") is not True:
            raise AppError("Confirm kernel modules access",409)
        job=start_restore(config,{"remote_request_id":request_id,"remote_request_peer":peer_id,"remote_request_digest":digest})
        return remote_restore_status_view(job)


def remote_restore_status(payload,peer_id):
    request_id=remote_restore_uuid(payload.get("request_id"))
    if payload.get("destination_server_id")!=load_state()["server_id"]:
        raise AppError("Wrong restore destination",409)
    job=remote_restore_find(peer_id,request_id)
    if not job:
        return {"status":"not_found","request_id":request_id,"destination":public_server_info()}
    return remote_restore_status_view(job)


def proxy_remote_restore_status(payload):
    peer_id=payload.get("destination_server_id")
    get_peer(peer_id)
    request_id=remote_restore_uuid(payload.get("request_id"))
    result=signed_peer_json(peer_id,"/peer/restore/status","POST",{"request_id":request_id,"destination_server_id":peer_id},timeout=60)
    if result.get("destination",{}).get("server_id")!=peer_id or result.get("request_id")!=request_id:
        raise AppError("Remote status identity mismatch",409)
    return result


def backup_catalog_action(payload):
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("Another operation is active or requires recovery",409)
        action=payload.get("action")
        if action not in {"verify","delete","pin","unpin"}:
            raise AppError("Invalid backup action",400)
        root=str(payload.get("root") or "")
        matches=[v for v in backup_catalog(root) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
        if len(matches)!=1:
            raise AppError("Backup version not found",404)
        version=matches[0]
        folder=host_to_local(version["path"])
        if action in {"pin","unpin"}:
            pins=backup_pins()
            if action=="pin": pins.add(version["id"])
            else: pins.discard(version["id"])
            atomic_write_json(pin_file(),sorted(pins))
            return {"ok":True,"status":action}
        if action=="verify":
            verify_backup_folder(folder)
            return {"ok":True,"status":"verified"}
        if payload.get("confirmed") is not True:
            raise AppError("Deletion requires confirmation",400)
        return delete_backup_version(version)


def group_after_backup_deletion(data,manifest):
    if data.get("format")!="vfe-backup-group" or data.get("group_id")!=manifest["group_id"]:
        raise AppError("Invalid backup group identity",409)
    versions=data.get("versions")
    if not isinstance(versions,list) or sum(v.get("id")==manifest["backup_id"] for v in versions)!=1:
        raise AppError("Backup group member identity mismatch",409)
    updated=copy.deepcopy(data)
    updated["versions"]=[v for v in versions if v["id"]!=manifest["backup_id"]]
    # Keep edges for surviving consumers even when their provider was deleted.
    # Group recovery must still reject a missing provider, not silently detach it.
    updated["network_dependencies"]=[e for e in data.get("network_dependencies",[]) if e.get("container_id")!=manifest["container_id"]]
    return updated


def delete_backup_version(version):
    if any(job.get("remote_retry") and job.get("remote_status")!="completed" and any(v.get("id")==version["id"] for v in job.get("versions",[])) for job in backup_records()):
        raise AppError("Local backup is protected while scheduled remote copy is pending",409)
    if version["id"] in backup_pins():
        raise AppError("Protected backup version; unpin it first",409)
    folder=host_to_local(version["path"])
    if any(job.get("status") not in {"completed","completed_with_errors"} and any(v.get("id")==version["id"] for v in job.get("versions",[])) for job in backup_records()):
        raise AppError("Incomplete backup group is protected",409)
    # Group references must never silently become invalid.
    group=safe_backup_child(safe_backup_child(folder.parent.parent,"_backup_groups"),folder.name+".json")
    data=None
    if group.is_symlink():
        raise AppError("Unsafe group manifest",409)
    if group.is_file():
        data=json.loads(group.read_text())

    # Remove only recognized backup contents; reject unexpected files or nested mounts.
    m=verify_backup_folder(folder)
    if m.get("backup_id")!=version["id"]:
        raise AppError("Backup identity mismatch",409)
    updated=group_after_backup_deletion(data,m) if data is not None else None
    expected={x["name"] for x in m["files"]}|{"manifest.json","checksums.sha256"}
    actual=set()
    for file in folder.rglob("*"):
        if file.is_symlink():
            raise AppError("Unexpected symlink in backup folder",409)
        if file.is_file():
            actual.add(str(file.relative_to(folder)))
    if actual!=expected:
        raise AppError("Unexpected files in backup folder; refusing deletion",409)
    assert_no_nested_mounts(folder)
    # Hide only the selected archive before updating group metadata. A failed
    # metadata write restores its visible path; an interrupted cleanup leaves
    # a private tombstone rather than exposing a partially deleted backup.
    tombstone=safe_backup_child(folder.parent,".deleting-"+str(uuid.uuid4()))
    folder.rename(tombstone)
    try:
        if updated is not None:
            if updated["versions"]:
                atomic_write_json(group,updated)
            else:
                group.unlink()
    except Exception:
        tombstone.rename(folder)
        raise
    shutil.rmtree(tombstone)
    return {"ok":True,"status":"deleted"}


# ---------- local backup scheduling ----------
SCHEDULE_LOCK = threading.RLock()


def schedule_file():
    return DATA_DIR / "backup-schedules.json"


def load_schedules():
    with SCHEDULE_LOCK:
        path = schedule_file()
        return json.loads(path.read_text()) if path.exists() else []


def save_schedules(items):
    with SCHEDULE_LOCK:
        atomic_write_json(schedule_file(), items)


def schedule_due(profile, now):
    # UTC avoids duplicate or missing executions at daylight-saving transitions.
    hour, minute = map(int, profile["time"].split(":"))
    if now.hour != hour or now.minute != minute:
        return False
    if profile["frequency"] == "weekly" and now.weekday() != profile["weekday"]:
        return False
    if profile["frequency"] == "monthly" and now.day != profile["monthday"]:
        return False
    return profile.get("last_slot") != now.strftime("%Y-%m-%dT%H:%MZ")


def configure_schedule_destination(plan,payload):
    local=load_state()["server_id"]
    destination=payload.get("destination_server_id") or local
    if not isinstance(destination,str):
        raise AppError("Invalid backup destination",400)
    plan["destination_server_id"]=destination
    if destination==local:
        return
    get_peer(destination)
    path=payload.get("remote_path")
    if not isinstance(path,str) or not path.startswith("/mnt/") or len(Path(path).parts)<4 or ".." in Path(path).parts or any(ord(c)<32 for c in path):
        raise AppError("Select a dedicated remote backup storage folder",400)
    if payload.get("remote_confirmed") is not True:
        raise AppError("Confirm trusted LAN remote backup",400)
    plan.update(remote_path=path,remote_confirmed=True)


def schedule_action(payload):
    with SCHEDULE_LOCK:
        profiles = load_schedules()
        action = payload.get("action")
        pid = str(payload.get("id") or "")
        existing = next((p for p in profiles if p["id"] == pid), None)
        if action in {"delete", "toggle"}:
            if not existing:
                raise AppError("Schedule not found",404)
            if action == "delete":
                profiles.remove(existing)
            else:
                existing["enabled"] = not existing["enabled"]
        elif action == "create":
            name = str(payload.get("name") or "").strip()[:100]
            frequency = payload.get("frequency")
            time_value = str(payload.get("time") or "")
            if not name or frequency not in {"daily","weekly","monthly"} or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",time_value):
                raise AppError("Invalid schedule name, frequency or UTC time",400)
            try:
                weekday = int(payload.get("weekday",0))
                monthday = int(payload.get("monthday",1))
                keep = int(payload.get("keep",5))
            except (ValueError,TypeError):
                raise AppError("Invalid retention or schedule day",400)
            if not 0<=weekday<=6 or not 1<=monthday<=28 or not 1<=keep<=365:
                raise AppError("Invalid retention or schedule day",400)
            plan={"container_ids":payload.get("container_ids"),"path":str(payload.get("path") or ""),"exact_images":payload.get("exact_images") is True,"destination_server_id":load_state()["server_id"]}
            configure_schedule_destination(plan,payload)
            _, containers=backup_plan(plan)
            if len(profiles)>=100:
                raise AppError("Schedule limit reached",409)
            profiles.append({"id":str(uuid.uuid4()),"name":name,"frequency":frequency,"time":time_value,"weekday":weekday,"monthday":monthday,"keep":keep,"enabled":False,"plan":plan,"containers":[p["name"] for p in containers],"last_slot":"","last_result":"Created; enable when ready"})
        else:
            raise AppError("Invalid schedule action",400)
        save_schedules(profiles)
        return profiles


def schedule_tick(now):
    # Mark the slot before starting to avoid a duplicate after a crash.
    with SCHEDULE_LOCK:
        profiles=load_schedules()
        due=[p for p in profiles if p["enabled"] and schedule_due(p,now)]
        for p in due:
            p["last_slot"]=now.strftime("%Y-%m-%dT%H:%MZ")
            p["last_result"]="Attempting backup"
        if due:
            save_schedules(profiles)
    for profile in due:
        try:
            job=start_backup({**profile["plan"],"schedule_id":profile["id"],"retention_keep":profile["keep"]})
            result="Started "+job["id"]
        except Exception as exc:
            result="Skipped: "+str(exc)
        with SCHEDULE_LOCK:
            profiles=load_schedules()
            for p in profiles:
                if p["id"]==profile["id"]:
                    p["last_result"]=result
            save_schedules(profiles)


def schedule_loop():
    while True:
        try:
            schedule_tick(datetime.now(timezone.utc))
            retry_scheduled_remote_backups()
        except Exception:
            LOG.exception("Backup scheduler failed")
        time.sleep(15)


def pin_file():
    return DATA_DIR / "backup-pins.json"


def backup_pins():
    path=pin_file()
    return set(json.loads(path.read_text())) if path.exists() else set()


def backup_retention(job,payload):
    # Only run after publishing a verified new version. Single-container groups
    # are deliberately the only eligible automatic deletion targets in this beta.
    keep=payload.get("retention_keep")
    if not isinstance(keep,int) or not 1<=keep<=365:
        return
    if len(job.get("versions",[]))!=1:
        job["retention_result"]="Skipped: multi-container group protected"
        return
    new=job["versions"][0]
    catalog=backup_catalog(job["backup_root"])
    fresh=next((v for v in catalog if v["id"]==new["id"]),None)
    if not fresh:
        return
    candidates=[v for v in catalog if v["server_id"]==fresh["server_id"] and v["container_name"]==fresh["container_name"]]
    # Never prune backups from other manual/scheduled profiles: only versions
    # explicitly created by the same profile qualify.
    owned={v["id"] for old in backup_records() if old.get("status")=="completed" and old.get("schedule_id")==payload.get("schedule_id") for v in old.get("versions",[])}
    owned.add(new["id"])
    candidates=[v for v in candidates if v["id"] in owned]
    removed=0
    warnings=[]
    for v in candidates[keep:]:
        if v["id"]==new["id"] or v["id"] in backup_pins():
            continue
        try:
            delete_backup_version(v)
            removed+=1
        except Exception as exc:
            warnings.append(str(exc))
    job["retention_result"]=f"Removed {removed} old versions"+("; "+ "; ".join(warnings) if warnings else "")


# ---------- remote backup replication ----------
# Capture locally first, then transfer to an isolated receiver. The original
# remains usable if the remote server is unavailable. Peer traffic is trusted LAN only.
def remote_backup_journal(job_id):
    try:
        if str(uuid.UUID(job_id)) != job_id:
            raise ValueError()
    except (ValueError,TypeError,AttributeError):
        raise AppError("Invalid remote backup job ID",400)
    return DATA_DIR / "remote-backups" / (job_id+".json")


def remote_backup_active():
    for path in (DATA_DIR / "remote-backups").glob("*.json"):
        if json.loads(path.read_text()).get("status") not in {"completed","aborted"}:
            return True
    return False


def remote_backup_root(path, create=False):
    if not isinstance(path,str) or not path.startswith("/mnt/"):
        raise AppError("Remote backup requires a dedicated /mnt storage folder",400)
    root=host_to_local(path)
    if root.exists() and not root.is_dir():
        raise AppError("Destination backup path is not a directory",409)
    # Never create a missing disk or pool name under /mnt.
    parts=Path(os.path.normpath(path)).parts
    if len(parts)<4 or parts[1]!="mnt" or not (HOST_PREFIX / "mnt" / parts[2]).is_dir():
        raise AppError("Destination storage disk or pool is unavailable",409)
    if any(part.startswith((".vfe-",".partial-")) for part in root.parts):
        raise AppError("Protected storage path",409)
    # A backup repository must not be inside a workload's storage.
    client=DockerClient()
    for c in client.containers():
        info=client.inspect_container(c["Id"])
        for m in info.get("Mounts",[]):
            source=str(m.get("Source") or "")
            if agent_inspect(info) and (source,m.get("Destination")) in {("/mnt","/host/mnt"),("/var/lib/docker/volumes","/host/var/lib/docker/volumes")}:
                continue
            if source.startswith("/") and paths_overlap(root,HOST_PREFIX/source.lstrip("/")):
                raise AppError("Backup repository overlaps container storage: "+container_summary(c)["name"],409)
    if create:
        root.mkdir(mode=0o700,parents=True,exist_ok=True)
        root=host_to_local(path)
        if not root.is_dir():
            raise AppError("Destination backup directory could not be created",409)
    return root


def existing_copy_spec(spec):
    if not isinstance(spec,dict) or set(spec)!={"origin_id","origin_name","group_id","id","container_name","stamp","manifest_sha256"}:
        raise AppError("Invalid existing backup identity",400)
    if not all(isinstance(v,str) and v for v in spec.values()):
        raise AppError("Invalid existing backup identity",400)
    for key in ("origin_id","group_id","id"):
        try:
            if str(uuid.UUID(spec[key]))!=spec[key]:
                raise ValueError()
        except ValueError:
            raise AppError("Invalid backup UUID",400)
    if not re.fullmatch(r"[0-9a-f]{64}",spec["manifest_sha256"]) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-f]{8}",spec["stamp"]):
        raise AppError("Invalid backup stamp or digest",400)
    return spec


def validate_independent_copy(manifest,group):
    if group.get("group_id")!=manifest["group_id"] or [x.get("id") for x in group.get("versions",[])].count(manifest["backup_id"])!=1:
        raise AppError("Backup group identity mismatch",409)
    cid=manifest.get("container_id")
    if not cid or manifest.get("network_provider") or any(cid in (edge.get("container_id"),edge.get("provider_id")) for edge in group.get("network_dependencies",[])):
        raise AppError("Selected container requires dependency group transfer; not supported yet",409)


def select_existing_copy(payload):
    versions=backup_catalog(str(payload.get("root") or ""))
    matches=[v for v in versions if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
    if len(matches)!=1:
        raise AppError("Select one existing backup version",404)
    v=matches[0]
    folder=host_to_local(v["path"])
    m=verify_backup_folder(folder)
    group=safe_backup_child(safe_backup_child(folder.parent.parent,"_backup_groups"),folder.name+".json")
    if not group.is_file():
        raise AppError("Complete backup group metadata required",409)
    g=json.loads(group.read_text())
    validate_independent_copy(m,g)

    inspect=json.loads(safe_backup_child(folder,"container.json").read_text())
    if str((inspect.get("HostConfig") or {}).get("NetworkMode","")).startswith("container:") or ((inspect.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project"):
        raise AppError("Dependency-managed backup requires group transfer",409)
    spec=existing_copy_spec({"origin_id":m["server_id"],"origin_name":m["server_name"],"group_id":m["group_id"],"id":m["backup_id"],"container_name":m["container_name"],"stamp":folder.name,"manifest_sha256":backup_digest(folder/"manifest.json")})
    assert_no_nested_mounts(folder)
    return folder,spec


def existing_copy_worker(job,payload):
    peer_id=payload["destination_server_id"]
    reserved=False
    try:
        job["status"]="running"
        backup_progress(job,"verifying","Verifying existing archive")
        folder,spec=select_existing_copy(payload)
        peer=get_peer(peer_id)
        discovery=check_remote_restore_destination(payload)
        if discovery["status"]!="missing":
            raise AppError("Destination already contains a matching or conflicting backup",409)
        backup_progress(job,"remote_preflight","Checking destination storage")
        pre=signed_peer_json(peer_id,"/peer/backup/preflight","POST",{"root":payload["remote_root"]},timeout=60)
        size=sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
        if pre["free_bytes"]<size:
            raise AppError("Insufficient remote backup storage",409)
        job["transfer_total_bytes"]=size
        job["transfer_bytes"]=0
        backup_progress(job,"remote_reserve","Reserving destination storage")
        reserved=True
        receiver=signed_peer_json(peer_id,"/peer/backup/reserve","POST",{"job_id":job["id"],"root":payload["remote_root"],"existing_copy":spec},timeout=60)
        started=time.monotonic()
        backup_progress(job,"remote_transfer","Transferring existing backup",0,100)
        def progress(n,p):
            job["transfer_bytes"]=n
            elapsed=max(time.monotonic()-started,0.001)
            job["transfer_bytes_per_second"]=round(n/elapsed)
            job["transfer_eta_seconds"]=round(max(0,size-n)/job["transfer_bytes_per_second"]) if job["transfer_bytes_per_second"] else None
            backup_progress(job,"remote_transfer","Transferred "+str(n)+" bytes",min(100,max(0,p)),100)
        # Send the version contents into a dedicated receiver component directory.
        run_rsync_local_path(folder,receiver,validate_ipv4(str(peer["lan_ip"])),final_pass=True,delete_destination=False,progress_callback=progress)
        job["transfer_bytes"]=size
        job.pop("transfer_eta_seconds",None)
        job.pop("transfer_bytes_per_second",None)
        backup_progress(job,"remote_verify","Verifying destination archive")
        result=signed_peer_json(peer_id,"/peer/backup/commit","POST",{"job_id":job["id"],"stamp":spec["stamp"],"versions":[{"id":spec["id"],"container_name":spec["container_name"],"manifest_sha256":spec["manifest_sha256"]}]},timeout=TRANSFER_TIMEOUT)
        if result.get("status")!="completed":
            raise AppError("Remote publication not confirmed",409)
        job.update(status="completed",remote_status="completed",remote_versions=result["versions"])
        backup_progress(job,"completed","Verified backup copied; original retained",100,100)
    except Exception as exc:
        job.update(status="failed",remote_status="unconfirmed" if reserved else "failed",error=str(exc))
        if reserved:
            try:
                result=signed_peer_json(peer_id,"/peer/backup/abort","POST",{"job_id":job["id"]},timeout=60)
                if result.get("status")=="completed":
                    job.update(status="completed",remote_status="completed",remote_versions=result["versions"])
                elif result.get("status")=="aborted":
                    job["remote_status"]="failed"
            except Exception:
                pass
        backup_progress(job,job["status"],"Remote copy "+job["status"]+"; original retained")


def start_existing_copy(payload):
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("Another operation is active or requires recovery",409)
        if payload.get("remote_confirmed") is not True:
            raise AppError("Confirm trusted LAN transfer",400)
        peer_id=payload.get("destination_server_id")
        if peer_id==load_state()["server_id"]:
            raise AppError("Select a remote server",400)
        get_peer(peer_id)
        matches=[v for v in backup_catalog(str(payload.get("root") or "")) if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
        if len(matches)!=1:
            raise AppError("Select one existing backup version",404)
        spec=matches[0]
        job={"id":str(uuid.uuid4()),"type":"backup_copy","created_at":utc_now(),"status":"queued","phase":"queued","container_names":[spec["container_name"]],"runtime":[],"versions":[],"copy_backup_id":payload["id"],"copy_destination_id":peer_id,"copy_remote_root":payload.get("remote_root")}
        backup_save(job)
        threading.Thread(target=existing_copy_worker,args=(job,copy.deepcopy(payload)),daemon=True).start()
        return job


def remote_backup_endpoint(path,payload,peer_id,peer):
    if path=="/peer/backup/preflight":
        if active_source_job() or active_destination_transaction():
            raise AppError("Destination is busy or requires recovery",409)
        root=remote_backup_root(payload.get("root"),create=True)
        if not os.access(root,os.W_OK):
            raise AppError("Destination backup folder is not writable",409)
        return {"ok":True,"root":destination_host_path(root),"free_bytes":shutil.disk_usage(root).free}
    job_id=str(payload.get("job_id") or "")
    journal=remote_backup_journal(job_id)
    tx=json.loads(journal.read_text()) if journal.exists() else None
    if tx and tx["peer_id"]!=peer_id:
        raise AppError("Remote backup belongs to another peer",403)
    if path=="/peer/backup/reserve":
        retry=payload.get("retry") is True and "existing_copy" not in payload
        if tx and not (retry and tx["status"]=="aborted" and not tx.get("existing_copy") and not tx.get("versions")):
            raise AppError("Remote backup ID already reserved",409)
        if tx and tx.get("root") and tx["root"]!=payload.get("root"):
            raise AppError("Retry destination root differs from original",409)
        if active_source_job() or active_destination_transaction():
            raise AppError("Destination is busy or requires recovery",409)
        root=remote_backup_root(payload.get("root"),create=True)
        spec=existing_copy_spec(payload["existing_copy"]) if "existing_copy" in payload else None
        if spec and any(v["id"]==spec["id"] and v["server_id"]==spec["origin_id"] for v in backup_catalog(payload["root"])):
            raise AppError("Destination backup already exists",409)
        server=backup_server_dir(root,{"server_id":spec["origin_id"],"server_name":spec["origin_name"]} if spec else {"server_id":peer_id,"server_name":str(peer.get("server_name") or peer_id)})
        stage=safe_backup_child(server,".partial-remote-"+job_id+("-"+uuid.uuid4().hex[:12] if retry else ""))
        stage.mkdir(mode=0o700)
        tx={"job_id":job_id,"peer_id":peer_id,"status":"receiving","root":destination_host_path(root),"stage":destination_host_path(stage),"versions":[]}
        if spec:
            tx["existing_copy"]=spec
        atomic_write_json(journal,tx)
        try:
            receive=stage
            if spec:
                receive=safe_backup_child(stage,backup_component(spec["container_name"]))
                receive.mkdir(mode=0o700)
            return start_rsync_daemon_for_local_path(job_id,receive,str(peer.get("lan_ip") or ""))
        except Exception:
            tx["status"]="aborted"
            atomic_write_json(journal,tx)
            raise
    if not tx:
        if path=="/peer/backup/abort":
            atomic_write_json(journal,{"job_id":job_id,"peer_id":peer_id,"status":"aborted","versions":[]})
            return {"ok":True,"status":"aborted"}
        raise AppError("Remote backup is not reserved",409)
    if tx["status"]=="completed":
        return {"ok":True,"status":"completed","versions":tx["versions"]}
    if path=="/peer/backup/abort":
        stop_rsync_daemon(job_id)
        # Do not discard partially published archives or permit another operation
        # until an administrator has inspected the journal.
        if tx["status"]=="publishing":
            raise AppError("Partial publication requires manual recovery",409)
        tx["status"]="aborted"
        atomic_write_json(journal,tx)
        return {"ok":True,"status":"aborted"}
    if path!="/peer/backup/commit" or tx["status"]!="receiving":
        raise AppError("Remote backup transaction is not receiving",409)
    stop_rsync_daemon(job_id)
    stage=host_to_local(tx["stage"])
    server=stage.parent
    expected=payload.get("versions")
    if not isinstance(expected,list) or not 1<=len(expected)<=100:
        raise AppError("Invalid remote backup inventory",400)
    prepared=[]
    names=set()
    stamp=str(payload.get("stamp") or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-f]{8}",stamp):
        raise AppError("Invalid backup version timestamp",400)
    spec=tx.get("existing_copy")
    if spec and (len(expected)!=1 or stamp!=spec["stamp"] or expected[0]!={"id":spec["id"],"container_name":spec["container_name"],"manifest_sha256":spec["manifest_sha256"]}):
        raise AppError("Existing copy reservation differs from publication",409)
    for item in expected:
        component=backup_component(item["container_name"])
        if component in names:
            raise AppError("Duplicate backup folder",409)
        names.add(component)
        folder=safe_backup_child(stage,component)
        m=verify_backup_folder(folder)
        if m["server_id"]!=(spec["origin_id"] if spec else peer_id) or m["group_id"]!=(spec["group_id"] if spec else job_id) or m["backup_id"]!=item["id"] or m["container_name"]!=item["container_name"]:
            raise AppError("Remote archive identity mismatch",409)
        if spec and (m["server_name"]!=spec["origin_name"] or m.get("network_provider")):
            raise AppError("Unsupported existing backup dependency or identity",409)
        # Manifest is bound to the signed request; data files are checked against it.
        if backup_digest(folder/"manifest.json")!=item["manifest_sha256"]:
            raise AppError("Remote manifest digest mismatch",409)
        actual=set()
        for file in folder.rglob("*"):
            if file.is_symlink():
                raise AppError("Unexpected link in received backup",409)
            if file.is_file():
                actual.add(str(file.relative_to(folder)))
                os.chmod(file,0o600)
            elif file.is_dir():
                os.chmod(file,0o700)
            else:
                raise AppError("Unexpected special file in received backup",409)
        if actual!={x["name"] for x in m["files"]}|{"manifest.json","checksums.sha256"}:
            raise AppError("Unexpected received files",409)
        os.chmod(folder,0o700)
        parent=safe_backup_child(server,component)
        parent.mkdir(mode=0o700,exist_ok=True)
        final=safe_backup_child(parent,stamp)
        if final.exists():
            raise AppError("Remote backup version already exists",409)
        prepared.append((folder,final,m))
    if {x.name for x in stage.iterdir()}!=names:
        raise AppError("Unexpected incoming backup folders",409)
    group=safe_backup_child(server,"_backup_groups")
    group.mkdir(mode=0o700,exist_ok=True)
    group_file=safe_backup_child(group,stamp+".json")
    if group_file.exists():
        raise AppError("Remote backup group already exists",409)
    tx["status"]="publishing"
    atomic_write_json(journal,tx)
    for folder,final,m in prepared:
        folder.rename(final)
        tx["versions"].append({"id":m["backup_id"],"container_name":m["container_name"],"server_name":m["server_name"],"path":destination_host_path(final),"bytes":sum(x["bytes"] for x in m["files"])})
        atomic_write_json(journal,tx)
    atomic_write_json(group_file,{"format":"vfe-backup-group","schema":1,"group_id":spec["group_id"] if spec else job_id,"created_at":utc_now(),"versions":tx["versions"],"partial":payload.get("partial") is True,"network_dependencies":[{"container_id":m["container_id"],"provider_id":m["network_provider"]} for _,_,m in prepared if m.get("network_provider")]})
    stage.rmdir()
    tx["status"]="completed"
    atomic_write_json(journal,tx)
    return {"ok":True,"status":"completed","versions":tx["versions"]}


REMOTE_RETRY_INTERVAL = 15 * 60
REMOTE_RETRY_LIMIT = 24


def update_remote_retry_deadline(job, now=None):
    if not job.get("remote_retry"):
        return
    count=int(job.get("remote_retry_count",0))
    if job.get("remote_status")=="completed":
        job["remote_next_attempt"]=None
    elif count>=REMOTE_RETRY_LIMIT:
        # Preserve the actual transfer outcome, including uncertain commits.
        job["remote_retry_exhausted"]=True
        job["remote_next_attempt"]=None
    else:
        job["remote_next_attempt"]=(time.time() if now is None else now)+REMOTE_RETRY_INTERVAL


def remote_retry_due(job, now):
    return (job.get("remote_retry") and not job.get("remote_retry_exhausted")
            and int(job.get("remote_retry_count",0))<REMOTE_RETRY_LIMIT
            and job.get("remote_status") in {"failed","unconfirmed","transferring"}
            and job.get("status") in {"completed","completed_with_errors"}
            and bool(job.get("versions")) and bool(job.get("remote_stamp"))
            and float(job.get("remote_next_attempt") or 0)<=now)


def replicate_backup(job,payload,server_dir,stamp):
    peer_id=payload["destination_server_id"]
    stage=None
    reserved=False
    try:
        peer=get_peer(peer_id)
        retry=payload.get("retry") is True
        if retry:
            # Reconcile a lost commit response before sending anything again.
            result=signed_peer_json(peer_id,"/peer/backup/abort","POST",{"job_id":job["id"]},timeout=30)
            if result.get("status")=="completed":
                if {v["id"] for v in result.get("versions",[])}!={v["id"] for v in job["versions"]}:
                    raise AppError("Remote completed inventory differs; manual review required",409)
                job.update(remote_status="completed",remote_versions=result["versions"],remote_error="")
                return
            if result.get("status")!="aborted":
                raise AppError("Previous transfer not safely aborted",409)
        signed_peer_json(peer_id,"/peer/backup/preflight","POST",{"root":payload["remote_path"]},timeout=30)
        # New private staging each attempt, never overwrite a prior partial.
        stage=safe_backup_child(server_dir,".partial-send-"+job["id"]+"-"+uuid.uuid4().hex[:12])
        stage.mkdir(mode=0o700)
        expected=[]
        for v in job["versions"]:
            folder=host_to_local(v["path"])
            manifest=verify_backup_folder(folder)
            if manifest["backup_id"]!=v["id"] or manifest["group_id"]!=job["id"]:
                raise AppError("Local backup identity changed",409)
            target=safe_backup_child(stage,backup_component(v["container_name"]))
            copy_snapshot(folder,target)
            expected.append({"id":v["id"],"container_name":v["container_name"],"manifest_sha256":backup_digest(target/"manifest.json")})
        reserved=True
        receiver=signed_peer_json(peer_id,"/peer/backup/reserve","POST",{"job_id":job["id"],"root":payload["remote_path"],"retry":retry},timeout=60)
        def transfer_progress(byte_count,percent):
            now=time.monotonic()
            if now-transfer_progress.last>=1:
                transfer_progress.last=now
                backup_progress(job,"remote_transfer","Transferring archives: "+str(byte_count)+" bytes",min(100,max(0,percent)),100)
        transfer_progress.last=0
        backup_progress(job,"remote_transfer","Sending verified archives to paired server")
        run_rsync_local_path(stage,receiver,validate_ipv4(str(peer["lan_ip"])),final_pass=True,delete_destination=False,progress_callback=transfer_progress)
        backup_progress(job,"remote_verify","Waiting for destination checksum verification")
        result=signed_peer_json(peer_id,"/peer/backup/commit","POST",{"job_id":job["id"],"stamp":stamp,"versions":expected,"partial":bool(job.get("member_failures"))},timeout=TRANSFER_TIMEOUT)
        if result.get("status")!="completed" or {v["id"] for v in result.get("versions",[])}!={v["id"] for v in job["versions"]}:
            raise AppError("Remote backup publication not confirmed",409)
        job.update(remote_versions=result["versions"],remote_status="completed",remote_error="")
    except Exception as exc:
        job["remote_status"]="unconfirmed" if reserved else "failed"
        job["remote_error"]=str(exc)
        if reserved:
            try:
                result=signed_peer_json(peer_id,"/peer/backup/abort","POST",{"job_id":job["id"]},timeout=30)
                if result.get("status")=="completed" and {v["id"] for v in result.get("versions",[])}=={v["id"] for v in job["versions"]}:
                    job.update(remote_status="completed",remote_versions=result["versions"],remote_error="")
                elif result.get("status")=="aborted":
                    job["remote_status"]="failed"
            except Exception:
                pass
    finally:
        if stage is not None and stage.is_dir() and not stage.is_symlink():
            # Only our disposable outgoing copy; original archives stay intact.
            try:
                assert_no_nested_mounts(stage)
                shutil.rmtree(stage)
            except Exception as exc:
                job["remote_cleanup_warning"]=str(exc)
        update_remote_retry_deadline(job)
        backup_save(job)


def retry_scheduled_remote_backups():
    # Retry one pending copy at a time, without stopping containers again.
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            return
        now=time.time()
        pending=[j for j in backup_records() if remote_retry_due(j,now)]
        if not pending:
            return
        job=min(pending,key=lambda j:j["created_at"])
        job["remote_previous_status"]=job["status"]
        # Persist the attempt before starting the worker, including across crashes.
        job.update(status="running",phase="remote_retry",remote_status="transferring",remote_retry_count=int(job.get("remote_retry_count",0))+1,remote_next_attempt=None)
        job["detail"]=f"Remote retry {job['remote_retry_count']}/{REMOTE_RETRY_LIMIT}"
        backup_save(job)
        threading.Thread(target=retry_remote_backup_worker,args=(job,),daemon=True).start()


def retry_remote_backup_worker(job):
    try:
        # Recheck actual archive paths and server directory before sending.
        folders=[host_to_local(v["path"]) for v in job["versions"]]
        server_dir=folders[0].parent.parent
        if any(f.parent.parent!=server_dir or f.name!=job["remote_stamp"] for f in folders):
            raise AppError("Local backup group paths differ",409)
        replicate_backup(job,{"destination_server_id":job["remote_destination"],"remote_path":job["remote_path"],"retry":True},server_dir,job["remote_stamp"])
    except Exception as exc:
        job.update(remote_status="failed",remote_error=str(exc))
        update_remote_retry_deadline(job)
    finally:
        update_remote_retry_deadline(job)
        detail="Verified local backups retained; remote "+str(job.get("remote_status"))
        if job.get("remote_retry_exhausted"):
            detail+="; automatic retries stopped (24/24)"
        job.update(status=job.pop("remote_previous_status","completed_with_errors"),phase="completed",detail=detail,units_done=None,units_total=None)
        backup_save(job)


def backup_stop_components(plans):
    groups = {p["id"]: {p["id"]} for p in plans}
    def merge(a,b):
        joined=groups[a]|groups[b]
        for cid in joined:
            groups[cid]=joined
    for i,p in enumerate(plans):
        if p.get("network_provider") in groups:
            merge(p["id"],p["network_provider"])
        for q in plans[:i]:
            if any(paths_overlap(host_to_local(x["source"]),host_to_local(y["source"])) for x in p["mounts"] for y in q["mounts"]):
                merge(p["id"],q["id"])
    return groups


def backup_member_failure(job,p,phase,error):
    entry={"container_id":p["id"],"container_name":p["name"],"phase":phase,"error":str(error)}
    job.setdefault("member_failures",[]).append(entry)
    backup_progress(job,phase,"FAILED "+p["name"]+": "+str(error))


def backup_capture_member(job, payload, client, server, server_dir, stage, stamp, index, plans, p):
    backup_progress(job,"archiving","Capturing "+p["name"],index,len(plans))
    component = backup_component(p["name"])
    folder = stage / component
    folder.mkdir(mode=0o700)
    atomic_write_json(folder / "container.json", p["inspect"])
    name, xml = find_saved_template(p["name"])
    if xml:
        (folder / ("my-" + component + ".xml")).write_text(xml, encoding="utf-8")
    manifest = {"schema":2,"format":"vfe-docker-backup","backup_id":str(uuid.uuid4()),"group_id":job["id"],"created_at":utc_now(),"server_id":server["server_id"],"server_name":server["server_name"],"container_name":p["name"],"container_id":p["id"],"image":(p["inspect"].get("Config") or {}).get("Image"),"image_id":p["inspect"].get("Image"),"running":p["running"],"mounts":[],"runtime_dependencies":p.get("runtime_dependencies",[]),"network_provider":p.get("network_provider"),"files":[]}
    seen = {}
    for m in p["mounts"]:
        source = m["source"]
        if source not in seen:
            local = host_to_local(source)
            assert_no_nested_mounts(local)
            category = "volumes" if m["type"] == "volume" else "appdata" if "/appdata/" in source else "external-mounts"
            sub = folder / category
            sub.mkdir(mode=0o700, exist_ok=True)
            archive = sub / (backup_component(local.name) + "-" + str(len(seen)+1) + ".tar.gz")
            backup_progress(job,"archiving",p["name"]+": "+source,index,len(plans))
            subprocess.run(["tar","--acls","--xattrs","--numeric-owner","-czf",str(archive),"-C",str(local.parent),"--",local.name],check=True,timeout=TRANSFER_TIMEOUT)
            seen[source] = str(archive.relative_to(folder))
        manifest["mounts"].append({**m,"archive":seen[source]})
    if payload.get("exact_images"):
        image = str(p["inspect"].get("Image") or "")
        if not IMAGE_ID_RE.fullmatch(image):
            raise AppError("Invalid source image identity",409)
        archive = folder / (component + "-image.tar")
        backup_progress(job,"archiving","Saving exact image for "+p["name"],index,len(plans))
        subprocess.run(["docker","image","save","-o",str(archive),image],check=True,timeout=TRANSFER_TIMEOUT)
        manifest["image_archive"] = archive.name
    atomic_write_json(folder / "networks.json", network_blueprint(client, p["inspect"]))
    (folder / "backup.log").write_text("Archive capture completed; SHA-256 verification follows.\n",encoding="utf-8")
    for file in sorted(folder.rglob("*")):
        if file.is_file():
            os.chmod(file,0o600)
            manifest["files"].append({"name":str(file.relative_to(folder)),"sha256":backup_digest(file),"bytes":file.stat().st_size})
    atomic_write_json(folder / "manifest.json", manifest)
    (folder / "checksums.sha256").write_text("".join(x["sha256"]+"  "+x["name"]+"\n" for x in manifest["files"]),encoding="utf-8")
    backup_progress(job,"verifying","Verifying "+p["name"],index,len(plans))
    verify_backup_folder(folder)
    parent = safe_backup_child(server_dir, component)
    parent.mkdir(mode=0o700,exist_ok=True)
    final = safe_backup_child(parent, stamp)
    if final.exists():
        raise AppError("Backup version already exists",409)
    return folder,final,manifest


def backup_worker(job, payload):
    import fcntl
    lock = None
    stage = None
    recovery_attempted = False
    errors = []
    try:
        lock = open("/host/var/lock/backup-unraid.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root, plans = backup_plan(payload)
        root.mkdir(parents=True, exist_ok=True)
        server = load_state()
        server_dir = backup_server_dir(root, server)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S") + "_" + job["id"][:8]
        stage = server_dir / (".partial-" + job["id"])
        stage.mkdir(mode=0o700)
        job.update(status="running", phase="stopping", runtime=[], source_server=server["server_name"], backup_root=destination_host_path(root), versions=[])
        backup_save(job)
        client = DockerClient()
        job["member_failures"] = []
        job["runtime"] = []
        # Components share a network namespace or storage. If one cannot stop,
        # no member of that component may be archived while a writer is live.
        components = backup_stop_components(plans)
        blocked = set()
        touched = set()
        for p in reversed(plans):
            cid = p["id"]
            if cid in blocked:
                continue
            backup_progress(job,"stopping","Stopping "+p["name"])
            touched.add(cid)
            job["runtime"] = [{k:q[k] for k in ("id","name","running","restart","network_provider")} | {"recovery_group":min(components[q["id"]])} for q in plans if q["id"] in touched]
            backup_save(job)
            try:
                client.set_restart_policy(cid, {"Name":"no","MaximumRetryCount":0})
                if p["running"]:
                    client.stop_container(cid)
                if (client.inspect_container(cid).get("State") or {}).get("Running"):
                    raise AppError("Backup source did not stop",409)
            except Exception as exc:
                blocked.update(components[cid])
                backup_member_failure(job,p,"stop",exc)
        versions = []
        job["verified_archive_count"]=0
        for index,p in enumerate(plans):
            if p["id"] in blocked:
                if not any(f["container_id"]==p["id"] for f in job["member_failures"]):
                    backup_member_failure(job,p,"skipped","Related container could not be stopped safely")
                continue
            try:
                if any((client.inspect_container(cid).get("State") or {}).get("Running") for cid in components[p["id"]]):
                    blocked.update(components[p["id"]])
                    raise AppError("Related container became active before archive capture",409)
                versions.append(backup_capture_member(job,payload,client,server,server_dir,stage,stamp,index,plans,p))
                job["verified_archive_count"]=len(versions)
                backup_save(job)
            except Exception as exc:
                backup_member_failure(job,p,"archive",exc)
        backup_progress(job,"restarting","Recovering original container runtime")
        errors = backup_recover_runtime(job)
        recovery_attempted = True
        job["recovery_errors"] = errors
        if not errors:
            job["runtime"] = []
        backup_save(job)
        backup_progress(job,"publishing","Publishing verified backup versions")
        if versions:
            group = safe_backup_child(server_dir, "_backup_groups")
            group.mkdir(mode=0o700,exist_ok=True)
            group_file = safe_backup_child(group, stamp+".json")
            if group_file.exists():
                raise AppError("Backup group already exists",409)
            for folder,final,manifest in versions:
                try:
                    folder.rename(final)
                except Exception as exc:
                    backup_member_failure(job,{"id":manifest["container_id"],"name":manifest["container_name"]},"publish",exc)
                    continue
                job["versions"].append({"id":manifest["backup_id"],"container_name":manifest["container_name"],"server_name":server["server_name"],"path":destination_host_path(final),"bytes":sum(x["bytes"] for x in manifest["files"])})
                backup_save(job)
            atomic_write_json(group_file,{"format":"vfe-backup-group","schema":1,"group_id":job["id"],"created_at":job["created_at"],"versions":job["versions"],"partial":bool(job["member_failures"]),"network_dependencies":[{"container_id":p["id"],"provider_id":p["network_provider"]} for p in plans if p["network_provider"]]})
            job.update(archive_path=destination_host_path(group_file),bytes=sum(x["bytes"] for x in job["versions"]))
        retain_failed_backup_members(job,server,server_dir,stage)
        if not any(stage.iterdir()):
            stage.rmdir()
        else:
            job["partial_path"] = destination_host_path(stage)
        if job["versions"] and payload.get("destination_server_id")!=server["server_id"]:
            # An incomplete network group cannot be represented safely by the
            # existing remote commit protocol. Independent failures can transfer.
            missing={f["container_id"] for f in job["member_failures"]}
            if any(p["network_provider"] and (p["id"] in missing or p["network_provider"] in missing) for p in plans):
                job.update(remote_status="skipped",remote_error="Incomplete VPN dependency group; verified local archives retained")
            else:
                job.update(phase="remote_transfer",remote_status="transferring",remote_destination=payload["destination_server_id"],remote_path=payload["remote_path"],remote_stamp=stamp,remote_retry=bool(payload.get("schedule_id")),remote_retry_count=0,remote_next_attempt=time.time()+REMOTE_RETRY_INTERVAL)
                backup_save(job)
                replicate_backup(job,payload,server_dir,stamp)
        if job["versions"] and not errors and not job.get("recovery_warnings") and not job["member_failures"] and (not job.get("remote_retry") or job.get("remote_status")=="completed"):
            backup_progress(job,"retention","Checking retention policy")
            try:
                backup_retention(job,payload)
            except Exception as exc:
                job["retention_result"]="Retention skipped: "+str(exc)
        else:
            job["retention_result"]="Retention skipped: "+("; ".join(reason for condition,reason in [(not job["versions"],"no published backups"),(bool(errors),"runtime recovery required"),(bool(job.get("recovery_warnings")),"runtime health warnings"),(bool(job["member_failures"]),"incomplete backup"),(bool(job.get("remote_retry")) and job.get("remote_status")!="completed","remote copy pending")] if condition) or "protected backup")
        status = "recovery_required" if errors else "completed_with_errors" if job["versions"] and (job["member_failures"] or job.get("recovery_warnings")) else "completed" if job["versions"] else "failed"
        job.update(status=status,phase=status,detail=f"{len(job['versions'])} verified backup(s) published; {len(job['member_failures'])} member failure(s); {len(errors)} runtime recovery failure(s)",units_done=None,units_total=None)
        if errors:
            job["error"]="Source runtime recovery failed: "+"; ".join(errors)
        elif job.get("recovery_warnings"):
            job["detail"] += "; runtime health warnings: "+"; ".join(job["recovery_warnings"])
    except Exception as exc:
        if not recovery_attempted:
            backup_progress(job,"recovering","Recovering original runtime after backup failure")
            errors = backup_recover_runtime(job)
        job.update(status="recovery_required" if errors else "completed_with_errors" if job.get("versions") else "failed",phase="failed",error=str(exc),recovery_errors=errors)
        if not errors:
            job["runtime"] = []
        if stage is not None and stage.is_dir() and not stage.is_symlink():
            # Global failure: preserve unknown staging contents, never guess they are invalid.
            if job.get("member_failures"):
                retain_failed_backup_members(job,server,server_dir,stage)
            job["partial_path"] = destination_host_path(stage)
    finally:
        backup_save(job)
        if lock:
            lock.close()


def destination_host_path(path):
    return "/" + str(path.relative_to(HOST_PREFIX))


def start_backup(payload):
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction() or backup_active():
            raise AppError("Another operation is active or requires recovery",409)
        if payload.get("destination_server_id") != load_state()["server_id"]:
            # Existing schedules retain local capture even if a peer was removed.
            if not payload.get("schedule_id"):
                get_peer(str(payload.get("destination_server_id") or ""))
            if not isinstance(payload.get("remote_path"),str) or not payload["remote_path"].startswith("/mnt/"):
                raise AppError("Select a remote backup storage folder",400)
            if payload.get("remote_confirmed") is not True:
                raise AppError("Remote backup requires trusted LAN confirmation",400)
            # Remote reachability must not prevent scheduled local capture.
            if not payload.get("schedule_id"):
                signed_peer_json(payload["destination_server_id"],"/peer/backup/preflight","POST",{"root":payload["remote_path"]},timeout=60)
        _, plans=backup_plan(payload)
        job = {"id":str(uuid.uuid4()),"container_names":[p["name"] for p in plans],"created_at":utc_now(),"status":"queued","phase":"queued","runtime":[],"containers":payload["container_ids"],"schedule_id":payload.get("schedule_id")}
        backup_save(job)
        threading.Thread(target=backup_worker,args=(job,copy.deepcopy(payload)),daemon=True).start()
        return job


# Local in-place restore: existing container and matching bind mounts only.
def restore_ipv4_pools(network):
    pools=[]
    for config in (network.get("IPAM") or {}).get("Config") or []:
        try:
            subnet=ipaddress.ip_network(config.get("Subnet") or "",strict=True)
        except ValueError:
            continue
        if subnet.version==4:
            pools.append((subnet,config))
    return pools


def validate_restore_static_ipv4(client,network,requested):
    if not isinstance(requested,str):
        raise AppError("Static IPv4 must be a string",400)
    try:
        address=ipaddress.IPv4Address(requested)
    except ValueError:
        raise AppError("Invalid static IPv4 address",400)
    if network.get("Name") in {"bridge","none","host"} or network.get("Driver") not in {"bridge","macvlan","ipvlan"}:
        raise AppError("Static IPv4 requires a supported user-defined network",409)
    pools=[(subnet,config) for subnet,config in restore_ipv4_pools(network) if address in subnet]
    if len(pools)!=1:
        raise AppError("Static IPv4 must belong to exactly one destination subnet",409)
    subnet,config=pools[0]
    reserved={str(subnet.network_address),str(subnet.broadcast_address),str(config.get("Gateway") or "")}
    reserved.update(str(v) for v in (config.get("AuxiliaryAddresses") or {}).values())
    if str(address) in reserved:
        raise AppError("Static IPv4 is reserved by the network",409)
    if address.is_unspecified or address.is_multicast or address.is_loopback or address.is_link_local:
        raise AppError("Static IPv4 is not a usable container address",409)
    # A Docker inventory check includes stopped containers with configured static IPs.
    for endpoint in (network.get("Containers") or {}).values():
        if str(endpoint.get("IPv4Address") or "").split("/")[0]==str(address):
            raise AppError("Static IPv4 already allocated on destination network",409)
    for item in client.containers():
        inspected=client.inspect_container(item["Id"])
        for name,endpoint in ((inspected.get("NetworkSettings") or {}).get("Networks") or {}).items():
            if endpoint.get("NetworkID")!=network["Id"] and name!=network["Name"]:
                continue
            configured=(endpoint.get("IPAMConfig") or {}).get("IPv4Address")
            if str(configured or "").split("/")[0]==str(address) or str(endpoint.get("IPAddress") or "").split("/")[0]==str(address):
                raise AppError("Static IPv4 already configured on destination container",409)
    return str(address)


def restore_network_options(client):
    return [{"name":n["Name"],"driver":n["Driver"],"id":n["Id"],"ipv4_subnets":[str(subnet) for subnet,_ in restore_ipv4_pools(n)],"static_ipv4":n["Name"] not in {"bridge","host","none"} and bool(restore_ipv4_pools(n)) and n["Driver"] in {"bridge","macvlan","ipvlan"}} for n in client.json_request("GET","/networks") if n.get("Scope")=="local" and not n.get("Ingress") and n.get("Driver") in {"bridge","macvlan","ipvlan","null"} and n.get("Name") and n.get("Id")]


def plan_restore_bridge_creation(client,spec):
    if not isinstance(spec,dict) or set(spec)!={"name","subnet"}:
        raise AppError("Provide a network name and IPv4 subnet",400)
    name=spec["name"]
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}",name) or name in {"bridge","host","none","default"}:
        raise AppError("Invalid custom bridge network name",400)
    try:
        subnet=ipaddress.IPv4Network(spec["subnet"],strict=True)
    except (ValueError,TypeError):
        raise AppError("Provide an IPv4 subnet in CIDR notation",400)
    private=[ipaddress.IPv4Network(x) for x in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")]
    if not any(subnet.subnet_of(x) for x in private) or not 24<=subnet.prefixlen<=28:
        raise AppError("Use a private IPv4 subnet with prefix /24 through /28",409)
    if client.inspect_network(name):
        raise AppError("Network name already exists; select the existing network instead",409)
    for network in client.json_request("GET","/networks"):
        for existing,_ in restore_ipv4_pools(network):
            if subnet.overlaps(existing):
                raise AppError("Subnet overlaps Docker network "+str(network.get("Name")),409)
    # /proc/net/route is the agent's namespace (host networking in the Unraid template).
    # Include directly connected and routed networks, except default routes.
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            fields=line.split()
            if len(fields)<8:
                raise ValueError("invalid route entry")
            dest=ipaddress.IPv4Address(bytes.fromhex(fields[1])[::-1])
            mask=ipaddress.IPv4Address(bytes.fromhex(fields[7])[::-1])
            route=ipaddress.IPv4Network((str(dest),str(mask)),strict=False)
            if route.prefixlen and subnet.overlaps(route):
                raise AppError("Subnet overlaps a route visible to the agent: "+str(route),409)
    except (OSError,ValueError) as exc:
        raise AppError("Unable to validate destination routes: "+str(exc),409)
    return {"Name":name,"Driver":"bridge","IPAM":{"Driver":"default","Config":[{"Subnet":str(subnet)}]}}


def plan_restore_network_attachments(info,mapping,client):
    host=info.get("HostConfig") or {}
    original=host.get("NetworkMode","bridge")
    source=(info.get("NetworkSettings") or {}).get("Networks") or {}
    if original in {"host","none"} or original.startswith("container:") or not 2<=len(source)<=8:
        raise AppError("Multi-network mapping requires 2–8 standalone archived networks",409)
    if not isinstance(mapping,dict) or set(mapping)!=set(source):
        raise AppError("Map every archived network exactly once",400)
    primary=original if original in source else "bridge" if original=="default" and "bridge" in source else next((name for name,ep in source.items() if ep.get("NetworkID")==original),None)
    if not primary:
        raise AppError("Cannot identify archived primary network",409)
    result={}
    ids=set()
    for name in [primary]+sorted(set(source)-{primary}):
        spec=mapping[name]
        if not isinstance(spec,dict) or set(spec)!={"name","id"} or not all(isinstance(v,str) and v for v in spec.values()):
            raise AppError("Invalid destination network mapping",400)
        found=client.inspect_network(spec["name"])
        if not found or found.get("Name")!=spec["name"] or found.get("Id")!=spec["id"] or found.get("Scope")!="local" or found.get("Ingress") or found.get("Driver")!="bridge" or found.get("Name")=="bridge":
            raise AppError("Multi-network restore requires existing user-defined local bridge networks",409)
        if found["Id"] in ids:
            raise AppError("Each archived network needs a distinct destination network",409)
        ids.add(found["Id"])
        result[name]={"name":found["Name"],"id":found["Id"]}
    return result,primary


def apply_restore_network(info,payload,client):
    host=info.get("HostConfig") or {}
    original=host.get("NetworkMode","bridge")
    networks=(info.get("NetworkSettings") or {}).get("Networks") or {}
    if payload.get("restore_networks") is not None:
        if any(payload.get(k) is not None for k in ("restore_network","restore_create_network","restore_ipv4")):
            raise AppError("Do not combine single and multiple network settings",400)
        if payload.get("restore_networks_confirmed") is not True:
            raise AppError("Explicitly confirm all network mappings",409)
        mapping,primary=plan_restore_network_attachments(info,payload["restore_networks"],client)
        host["NetworkMode"]=mapping[primary]["name"]
        host["PortBindings"]={}
        host["PublishAllPorts"]=False
        info["HostConfig"]=host
        info["NetworkSettings"]={"Networks":{}}
        info["_restore_network_id"]=mapping[primary]["id"]
        info["_restore_network_driver"]="bridge"
        info["_restore_networks"]=mapping
        return
    if original.startswith("container:") or len(networks)>1:
        raise AppError("Select explicit mappings for every archived network",409)
    selected=payload.get("restore_network")
    creation=payload.get("restore_create_network")
    if creation is not None:
        if selected is not None or payload.get("restore_ipv4") or original=="host":
            raise AppError("New bridge requires automatic addressing and no other network selection",409)
        if payload.get("restore_create_network_confirmed") is not True:
            raise AppError("Confirm creation of the destination bridge network",409)
        config=plan_restore_bridge_creation(client,creation)
        host["NetworkMode"]=config["Name"]
        host["PortBindings"]={}
        host["PublishAllPorts"]=False
        info["HostConfig"]=host
        info["NetworkSettings"]={"Networks":{}}
        info["_restore_network_id"]="pending-create:"+config["Name"]
        info["_restore_network_driver"]="bridge"
        info["_restore_create_network"]=config
        return
    if selected is None:
        if payload.get("restore_ipv4"):
            raise AppError("Static IPv4 requires a selected destination network",400)
        return
    if not isinstance(selected,str) or not selected or not isinstance(payload.get("restore_network_id"),str):
        raise AppError("Select a destination network",400)
    found=client.inspect_network(selected)
    if not found or found.get("Name")!=selected or found.get("Id")!=payload["restore_network_id"] or found.get("Scope")!="local" or found.get("Ingress") or found.get("Driver") not in {"bridge","macvlan","ipvlan","null"}:
        raise AppError("Destination network unavailable or changed; refresh selection",409)
    if original=="host":
        raise AppError("Host-network conversion requires manual review",409)
    requested=payload.get("restore_ipv4","")
    if not isinstance(requested,str):
        raise AppError("Invalid static IPv4 value",400)
    if requested:
        if payload.get("restore_ipv4_confirmed") is not True:
            raise AppError("Confirm static IPv4 is unused on the LAN and excluded from DHCP",409)
        info["_restore_ipv4"]=validate_restore_static_ipv4(client,found,requested)
    host["NetworkMode"]=selected
    host["PortBindings"]={}  # explicitly select new publications below
    host["PublishAllPorts"]=False
    info["HostConfig"]=host
    info["NetworkSettings"]={"Networks":{}}
    info["_restore_network_id"]=found["Id"]
    info["_restore_network_driver"]=found["Driver"]


def validate_recreate_config(info, manifest, folder, client, group_provider=False):
    name=manifest["container_name"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}",name) or str(info.get("Name","")).lstrip("/")!=name:
        raise AppError("Invalid archived container name",409)
    image=manifest.get("image_id","")
    if not IMAGE_ID_RE.fullmatch(image) or info.get("Image")!=image:
        raise AppError("Invalid archived image ID",409)
    host=info.get("HostConfig") or {}
    mode=host.get("NetworkMode","bridge")
    if (mode not in {"bridge","default","host","none"} and not info.get("_restore_network_id") and not (group_provider and mode.startswith("container:"))) or len((info.get("NetworkSettings") or {}).get("Networks") or {})>1:
        raise AppError("Only standard single-network containers can be recreated in this beta",409)
    if host.get("VolumesFrom") or host.get("Links") or host.get("AutoRemove") or host.get("Mounts") or host.get("Devices") or host.get("DeviceRequests"):
        raise AppError("Archived container uses unsupported runtime dependencies",409)
    archived={(m["source"],m["target"],m["type"],m.get("volume") if m["type"]=="volume" else None) for m in manifest["mounts"]}
    for mount in info.get("Mounts",[]):
        source=mount.get("Source")
        target=mount.get("Destination")
        dependency=backup_runtime_dependency(mount)
        if dependency:
            validate_backup_runtime_dependency(dependency)
            continue
        kind=mount.get("Type")
        if kind not in {"bind","volume"} or (source,target,kind,mount.get("Name") if kind=="volume" else None) not in archived:
            raise AppError("Archived mount is not covered by backup",409)
    if not client.inspect_image(image) and not manifest.get("image_archive"):
        ref=backup_restore_repository(manifest,folder)
        if not ref or registry_image_status(ref).get("status")!="available":
            raise AppError("Exact image missing and no reachable registry reference or image archive",409)
    template=safe_backup_child(folder,"my-"+backup_component(name)+".xml")
    if template.exists():
        root=ET.parse(template).getroot()
        if root.tag!="Container" or root.findtext("Name")!=name:
            raise AppError("Invalid archived Unraid template",409)
    return True


def backup_restore_repository(manifest,folder):
    reference=str(manifest.get("image") or "")
    if not IMAGE_ID_RE.fullmatch(reference) and reference:
        return reference
    template=safe_backup_child(folder,"my-"+backup_component(manifest["container_name"])+".xml")
    if template.is_file():
        root=ET.parse(template).getroot()
        if root.tag=="Container" and root.findtext("Name")==manifest["container_name"]:
            candidate=(root.findtext("Repository") or "").strip()
            if candidate and not IMAGE_ID_RE.fullmatch(candidate) and not candidate.startswith("-"):
                return validate_explicit_image_reference(candidate)
    return reference


def archived_socket_option(info,manifest,folder):
    if any(backup_runtime_dependency(m) and m.get("Source")=="/var/run/docker.sock" for m in info.get("Mounts",[])):
        return False
    template=safe_backup_child(folder,"my-"+backup_component(manifest["container_name"])+".xml")
    if not template.is_file():
        return False
    root=ET.parse(template).getroot()
    return root.tag=="Container" and root.findtext("Name")==manifest["container_name"] and any(
        n.get("Type")=="Path" and n.get("Target")=="/var/run/docker.sock" and (n.text or "").strip()=="/var/run/docker.sock" for n in root.findall("Config"))


def recreate_image(client,manifest,folder):
    image=manifest["image_id"]
    if client.inspect_image(image):
        return image
    if manifest.get("image_archive"):
        archive=folder
        for part in Path(manifest["image_archive"]).parts:
            archive=safe_backup_child(archive,part)
        subprocess.run(["docker","image","load","-i",str(archive)],check=True,timeout=TRANSFER_TIMEOUT)
    else:
        ref=validate_explicit_image_reference(backup_restore_repository(manifest,folder))
        if ref.startswith("-"):
            raise AppError("Invalid image reference",400)
        subprocess.run(["docker","image","pull",ref],check=True,timeout=IMAGE_PULL_TIMEOUT)
    if not client.inspect_image(image):
        raise AppError("Registry or archive did not provide the original image ID; refusing different image",409)
    return image


def recreate_payload(info,manifest,job_id):
    config=info.get("Config") or {}
    allowed={"User","Env","Cmd","Entrypoint","WorkingDir","ExposedPorts","Labels","Healthcheck","StopSignal","StopTimeout","Tty","OpenStdin","StdinOnce","AttachStdin","AttachStdout","AttachStderr","Domainname","Shell"}
    result={k:copy.deepcopy(v) for k,v in config.items() if k in allowed and v is not None}
    result["Image"]=info.get("_restore_verified_reference") or manifest["image_id"]
    result["Labels"]={**(result.get("Labels") or {}),"vfe.restore.job":job_id}
    host=sanitize_host_config(info.get("HostConfig") or {})
    host["RestartPolicy"]={"Name":"no","MaximumRetryCount":0}
    host["AutoRemove"]=False
    host["Binds"]=[]
    for m in info.get("Mounts",[]):
        source,target=(m.get("Name") if m.get("Type")=="volume" else m["Source"]),m["Destination"]
        if not source or ":" in source or ":" in target:
            raise AppError("Unsupported colon in bind path",409)
        dependency=backup_runtime_dependency(m)
        mode=dependency["restore_mode"] if dependency else (m.get("Mode") or ("rw" if m.get("RW",True) else "ro"))
        host["Binds"].append(source+":"+target+":"+mode)
    result["HostConfig"]=host
    if info.get("_restore_networks"):
        result["NetworkingConfig"]={"EndpointsConfig":{v["name"]:{} for v in info["_restore_networks"].values()}}
    elif info.get("_restore_network_id") and host["NetworkMode"] not in {"bridge","none","default"}:
        endpoint={"IPAMConfig":{"IPv4Address":info["_restore_ipv4"]}} if info.get("_restore_ipv4") else {}
        result["NetworkingConfig"]={"EndpointsConfig":{host["NetworkMode"]:endpoint}}
    return result


def validate_restore_volume(client,name,source):
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}",name):
        raise AppError("Invalid named volume",409)
    volume=client.inspect_volume(name)
    if not volume:
        raise AppError("Named volume "+name+" is missing; create an empty local volume first",409)
    if volume.get("Driver")!="local" or volume.get("Options") or volume.get("Mountpoint")!=source:
        raise AppError("Named volume "+name+" has a different or unsupported storage location",409)
    local=host_to_local(source)
    if not local.is_dir() or local.is_symlink() or os.path.ismount(local):
        raise AppError("Named volume mountpoint is not an ordinary directory",409)
    assert_no_nested_mounts(local)
    return local


def require_restore_storage_approval(payload,info,items):
    if info.get("_restore_replace_id"):
        if payload.get("replace_container_id")!=info["_restore_replace_id"] or payload.get("replace_confirmation")!="REPLACE CONTAINER":
            raise AppError("Replacement requires identity-specific typed confirmation",409)
        required=sorted(x["source"] for x in items if x["existed"])
        if payload.get("preserve_existing_paths")!=required or payload.get("existing_storage_policy","preserve")!="preserve":
            raise AppError("Replacement requires preservation of all existing storage",409)
        if payload.get("permanent_replace") is True and payload.get("permanent_confirmation")!="DELETE PREVIOUS CONTAINER":
            raise AppError("Permanent replacement requires additional typed confirmation",409)
        return
    if payload.get("permanent_replace"):
        raise AppError("Permanent replacement requires an eligible existing container",409)
    if not info.get("_restore_cross_server"):
        if payload.get("existing_storage_policy","preserve")!="preserve":
            raise AppError("Deletion is only supported for missing cross-server containers",409)
        return
    existing_id=info.get("_restore_existing_id")
    if existing_id and (payload.get("existing_container_id")!=existing_id or payload.get("existing_container_confirmed") is not True):
        raise AppError("Existing destination container requires explicit identity-specific approval",409)
    if existing_id and payload.get("existing_storage_policy","preserve")!="preserve":
        raise AppError("Existing containers currently support preservation only",409)
    required=sorted(x["source"] for x in items if x["existed"] and not x.get("volume"))
    policy=payload.get("existing_storage_policy","preserve")
    if policy not in {"preserve","delete"}:
        raise AppError("Invalid existing storage policy",400)
    if policy=="delete" and (not required or payload.get("delete_confirmation")!="DELETE ORIGINAL DATA"):
        raise AppError("Permanent deletion requires additional explicit confirmation",400)
    approved=payload.get("preserve_existing_paths",[])
    if not isinstance(approved,list) or not all(isinstance(x,str) for x in approved) or sorted(approved)!=required:
        raise AppError("Destination storage changed or existing directories were not explicitly approved: "+", ".join(required),409)


def alternate_restore_config(info,manifest,name,overrides=None):
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}",name) or name==manifest["container_name"]:
        raise AppError("Choose a different valid container name",400)
    host=info.get("HostConfig") or {}
    if host.get("NetworkMode","bridge") not in {"bridge","default"} and not info.get("_restore_network_id"):
        raise AppError("Alternate recovery requires an explicitly selected supported network",409)
    if host.get("PublishAllPorts"):
        raise AppError("Automatic port publication is unsupported in alternate recovery",409)
    mapping={}
    for m in manifest["mounts"]:
        source=m["source"]
        if m["type"]!="bind" or not source.startswith("/mnt/"):
            raise AppError("Alternate recovery requires ordinary bind storage",409)
        local=host_to_local(source)
        target=str(Path(source).parent/(local.name+"-restore-"+name))
        host_to_local(target)
        mapping[source]=target
    if overrides is not None:
        if not isinstance(overrides,dict) or set(overrides)!=set(mapping):
            raise AppError("Provide exactly one destination for each archived bind directory",400)
        for source,target in overrides.items():
            if not isinstance(target,str) or not target.startswith("/mnt/") or target!=os.path.normpath(target):
                raise AppError("Invalid destination storage path",400)
            local=host_to_local(target)
            if any(paths_overlap(local,host_to_local(original)) for original in mapping):
                raise AppError("Alternate destination overlaps original storage",409)
            mapping[source]=target
    for i,target in enumerate(mapping.values()):
        if any(paths_overlap(host_to_local(target),host_to_local(other)) for other in list(mapping.values())[:i]):
            raise AppError("Alternate storage destinations overlap",409)
    return mapping


def alternate_port_bindings(info,requested,inventory):
    original=(info.get("HostConfig") or {}).get("PortBindings") or {}
    if requested is None:
        return {}
    if not isinstance(requested,dict) or not set(requested)<=set(original):
        raise AppError("Only archived container ports may be published",400)
    occupied=set()
    for item in inventory:
        for key,bindings in ((item.get("HostConfig") or {}).get("PortBindings") or {}).items():
            protocol=key.rsplit("/",1)[-1]
            for binding in bindings or []:
                port=str(binding.get("HostPort") or "")
                if port.isdigit():
                    occupied.add((int(port),protocol))
    result={}
    for key,value in requested.items():
        if not re.fullmatch(r"[0-9]+/(tcp|udp|sctp)",key):
            raise AppError("Invalid archived container port",400)
        if not isinstance(value,int) or isinstance(value,bool) or not 1<=value<=65535:
            raise AppError("Host port must be between 1 and 65535",400)
        pair=(value,key.rsplit("/",1)[-1])
        if pair in occupied:
            raise AppError("Destination Docker port is already reserved: "+str(value)+"/"+pair[1],409)
        occupied.add(pair)
        result[key]=[{"HostIp":"0.0.0.0","HostPort":str(value)}]
    return result


def adapt_restored_host_metadata(info,server_name,target_name):
    config=info.setdefault("Config",{})
    metadata={"HOST_HOSTNAME":server_name,"HOST_CONTAINERNAME":target_name}
    config["Env"]=[v.partition("=")[0]+"="+metadata[v.partition("=")[0]] if v.partition("=")[0] in metadata else v for v in config.get("Env") or []]


def apply_restore_config_edits(info,payload,client,manifest):
    edits=payload.get("configuration_edits")
    if edits is None:
        return
    if not info.get("_restore_recreate") or not isinstance(edits,dict) or set(edits)-{"environment","repository","cpu_shares","nano_cpus","memory"}:
        raise AppError("Unsupported restore configuration edits",400)
    config=info.setdefault("Config",{})
    host=info.setdefault("HostConfig",{})
    if "environment" in edits:
        env=edits["environment"]
        original=config.get("Env") or []
        keys=[v.partition("=")[0] for v in original]
        if not isinstance(env,dict) or len(keys)!=len(set(keys)) or set(env)!=set(keys):
            raise AppError("Edit existing environment variables only; keys must match the archive",400)
        if any(not isinstance(v,str) or "\x00" in v or len(v)>65536 for v in env.values()):
            raise AppError("Invalid environment value",400)
        config["Env"]=[k+"="+env[k] for k in keys]
    if "repository" in edits:
        ref=edits["repository"]
        if not isinstance(ref,str) or len(ref)>512 or ref.startswith("-") or IMAGE_ID_RE.fullmatch(ref):
            raise AppError("Enter an explicit repository tag or digest",400)
        ref=validate_explicit_image_reference(ref)
        local=client.inspect_image(ref)
        if not local or local.get("Id")!=manifest["image_id"]:
            raise AppError("Edited repository must already resolve locally to the exact archived image ID",409)
        info["_restore_repository"]=ref
    for key,field,minimum,maximum in (("cpu_shares","CpuShares",2,262144),("nano_cpus","NanoCpus",1000000,1000000000000),("memory","Memory",6291456,1099511627776)):
        if key not in edits:
            continue
        value=edits[key]
        if type(value) is not int or (value!=0 and not minimum<=value<=maximum):
            raise AppError("Invalid resource limit: "+field,400)
        if field=="NanoCpus" and value and (host.get("CpuQuota") or host.get("CpuPeriod")):
            raise AppError("Archived CPU quota/period conflicts with NanoCPUs editing",409)
        if field=="Memory" and value and (host.get("MemoryReservation",0)>value or 0<host.get("MemorySwap",0)<value):
            raise AppError("Memory limit conflicts with archived reservation or swap",409)
        host[field]=value


def restore_plan(payload, group_provider=False):
    matches = [v for v in backup_catalog(str(payload.get("root") or "")) if v["id"] == payload.get("id") and v["path"] == payload.get("path")]
    if len(matches) != 1:
        raise AppError("Backup version not found",404)
    version = matches[0]
    folder = host_to_local(version["path"])
    manifest = verify_backup_folder(folder)
    # Archive origin is provenance, not a live network dependency. The actual
    # communicating peers are authenticated at the remote API boundary.
    cross_server=manifest["server_id"] != load_state()["server_id"]
    alternate=payload.get("alternate_name")
    target_name=alternate or manifest["container_name"]
    if alternate and group_provider:
        raise AppError("Alternate names are not supported in group recovery",409)
    if alternate and (not isinstance(alternate,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}",alternate) or alternate==manifest["container_name"]):
        raise AppError("Choose a different valid container name",400)
    existing = find_container_by_name(target_name)
    if alternate and existing:
        raise AppError("Alternate container name is already in use",409)
    if cross_server and existing and group_provider:
        raise AppError("Group recovery requires unused container names",409)
    client = DockerClient()
    replace=payload.get("replace_container") is True
    if replace and (alternate or group_provider or not existing):
        raise AppError("Replacement requires an existing standalone destination container",409)
    cid = existing["Id"] if existing else ""
    recreate = not existing or replace
    old=client.inspect_container(cid) if existing else None
    archived_info=json.loads(safe_backup_child(folder,"container.json").read_text())
    archived_compose=compose_identity(archived_info)
    current_compose=compose_identity(old) if old else None
    if archived_compose or current_compose:
        if recreate or group_provider or alternate or not archived_compose or archived_compose!=current_compose:
            raise AppError("Compose recovery requires an existing matching project, service and configuration hash; deploy and stop it using Compose first",409)
        validate_single_compose_service(old,[client.inspect_container(c["Id"]) for c in client.containers()])
        if payload.get("configuration_edits") or payload.get("adapt_host_metadata") or payload.get("restore_template_socket"):
            raise AppError("Compose recovery is data-only; edit configuration using Compose",409)
    info = archived_info if recreate else old
    if replace:
        host=old.get("HostConfig") or {}
        if is_self_container(cid) or agent_inspect(old) or host.get("AutoRemove") or host.get("NetworkMode","bridge") not in {"bridge","default"} or ((old.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project"):
            raise AppError("Destination container is not eligible for transactional replacement",409)
        if (info.get("HostConfig") or {}).get("NetworkMode","bridge") not in {"bridge","default"}:
            raise AppError("Replacement currently requires bridge networking",409)
        if any(m["type"]!="bind" for m in manifest["mounts"]):
            raise AppError("Replacement currently supports bind directories only",409)
        old_mounts={(m.get("Source"),m.get("Destination")) for m in old.get("Mounts",[]) if not backup_runtime_dependency(m)}
        archived={(m["source"],m["target"]) for m in manifest["mounts"]}
        if old_mounts!=archived:
            raise AppError("Replacement requires matching persistent storage mappings",409)
    info["_restore_replace_id"]=cid if replace else ""
    info["_restore_replace_runtime"]={"id":cid,"running":bool((old.get("State") or {}).get("Running")),"restart":(old.get("HostConfig") or {}).get("RestartPolicy") or {"Name":"no"}} if replace else None
    info["_restore_recreate"] = recreate
    info["_restore_cross_server"] = cross_server
    info["_restore_existing_id"] = cid if cross_server and existing and not replace else ""
    if cross_server and existing:
        host=old.get("HostConfig") or {}
        if host.get("AutoRemove"):
            raise AppError("Cannot restore into an automatically removed container",409)
    if payload.get("restore_ipv4") and payload.get("restore_network") is None:
        raise AppError("Static IPv4 requires explicit destination network selection",400)
    if any(payload.get(k) is not None for k in ("restore_network","restore_create_network","restore_networks")):
        if not recreate or replace or group_provider:
            raise AppError("Network selection is only supported for missing or alternate standalone containers",409)
        original_ports=set(((info.get("HostConfig") or {}).get("PortBindings") or {}).keys())|set(((info.get("Config") or {}).get("ExposedPorts") or {}).keys())
        apply_restore_network(info,payload,client)
        info["_restore_selectable_ports"]=sorted(original_ports)
    if recreate:
        validate_recreate_config(info, manifest, folder, client, group_provider)
        info["_restore_repository"]=backup_restore_repository(manifest,folder)
        if payload.get("restore_template_socket") is True:
            if not archived_socket_option(info,manifest,folder) or payload.get("socket_confirmed") is not True:
                raise AppError("Archived template Docker socket requires explicit approval",409)
            mount={"Type":"bind","Source":"/var/run/docker.sock","Destination":"/var/run/docker.sock","Mode":"rw","RW":True}
            validate_backup_runtime_dependency(backup_runtime_dependency(mount))
            info.setdefault("Mounts",[]).append(mount)
    remap=alternate_restore_config(info,manifest,alternate,payload.get("alternate_storage")) if alternate else {}
    if not alternate and ("alternate_storage" in payload or ("alternate_ports" in payload and not info.get("_restore_network_id"))):
        raise AppError("Custom storage and ports require alternate recovery",400)
    info["_restore_storage_map"]=remap
    info["_restore_port_options"]=info.get("_restore_selectable_ports",sorted(((info.get("HostConfig") or {}).get("PortBindings") or {}).keys()) if alternate else [])
    info["_restore_target_name"]=target_name
    info["_restore_alternate"]=bool(alternate)
    if is_self_container(cid) or agent_inspect(info):
        raise AppError("Cannot restore the agent",409)
    if info.get("Image") != manifest.get("image_id"):
        raise AppError("Current image differs from backup image; use the original image before restoring",409)
    if str((info.get("HostConfig") or {}).get("NetworkMode") or "").startswith("container:") and not group_provider:
        raise AppError("Dependency-managed containers require group recovery",409)
    current = {(m.get("Source"),m.get("Destination"),m.get("Type"),m.get("Name") if m.get("Type")=="volume" else None) for m in info.get("Mounts",[])}
    items=[]
    seen=set()
    for m in manifest["mounts"]:
        source=m["source"]
        kind=m["type"]
        volume=m.get("volume") if kind=="volume" else None
        if kind not in {"bind","volume"} or (source,m["target"],kind,volume) not in current:
            raise AppError("Archived mount configuration differs from target",409)
        if kind=="volume":
            validate_restore_volume(client,volume,source)
        if source in seen:
            continue
        seen.add(source)
        archive_root=host_to_local(source).name
        source=remap.get(source,source)
        local=host_to_local(source)
        if alternate and local.exists():
            raise AppError("Alternate restore storage already exists: "+source,409)
        if cross_server and local.exists() and kind=="volume" and (not local.is_dir() or any(local.iterdir())):
            raise AppError("Cross-server recovery requires an empty named volume: "+source,409)
        if (local.exists() and not local.is_dir()) or (not local.exists() and (not recreate or kind=="volume")) or local.is_symlink() or os.path.ismount(local):
            raise AppError("Restore requires an existing ordinary directory: "+source,409)
        assert_no_nested_mounts(local)
        if paths_overlap(local,folder) or any(paths_overlap(local,host_to_local(x["source"])) for x in items):
            raise AppError("Overlapping restore storage",409)
        items.append({"source":source,"archive":m["archive"],"archive_root":archive_root,"existed":local.exists(),"volume":volume})
    if not items and not group_provider:
        raise AppError("No restorable storage mounts",409)
    restore_inventory=[]
    for other in client.containers():
        if other["Id"]==cid:
            continue
        oi=client.inspect_container(other["Id"])
        restore_inventory.append(oi)
        mode=str((oi.get("HostConfig") or {}).get("NetworkMode") or "")
        if mode.startswith("container:") and mode.split(":",1)[1] in {cid,cid[:12],manifest["container_name"]}:
            raise AppError("Another container depends on the restore target",409)
        for mount in oi.get("Mounts",[]):
            source=str(mount.get("Source") or "")
            if agent_inspect(oi) and (source,mount.get("Destination")) in {("/mnt","/host/mnt"),("/var/lib/docker/volumes","/host/var/lib/docker/volumes")}:
                continue
            if source.startswith("/") and any(paths_overlap(HOST_PREFIX/source.lstrip("/"),host_to_local(x["source"])) for x in items):
                raise AppError("Restore storage shared with "+container_summary(other)["name"],409)
    if replace:
        # Conservative reservation check against all other Docker containers.
        requested={}
        for key,bindings in ((info.get("HostConfig") or {}).get("PortBindings") or {}).items():
            if len(bindings or [])!=1 or not str(bindings[0].get("HostPort","")).isdigit():
                raise AppError("Replacement requires explicit single host port bindings",409)
            requested[key]=int(bindings[0]["HostPort"])
        alternate_port_bindings(info,requested,restore_inventory)
    if alternate:
        for mount in info.get("Mounts",[]):
            if mount.get("Source") in remap:
                mount["Source"]=remap[mount["Source"]]
        if not info.get("_restore_network_id"):
            info["HostConfig"]["PortBindings"]=alternate_port_bindings(info,payload.get("alternate_ports"),restore_inventory)
        info["HostConfig"]["PublishAllPorts"]=False
    if info.get("_restore_network_id"):
        requested=payload.get("alternate_ports") or {}
        if requested and info["_restore_network_driver"]!="bridge":
            raise AppError("Published ports require bridge networking",409)
        port_info={"HostConfig":{"PortBindings":{key:[] for key in info["_restore_port_options"]}}}
        info["HostConfig"]["PortBindings"]=alternate_port_bindings(port_info,requested,restore_inventory)
    if payload.get("adapt_host_metadata") is True:
        if not recreate or group_provider:
            raise AppError("Host metadata adaptation requires standalone recreation",409)
        adapt_restored_host_metadata(info,public_server_info()["server_name"],target_name)
    if payload.get("configuration_edits") is not None:
        if group_provider:
            raise AppError("Group configuration editing is not supported",409)
        apply_restore_config_edits(info,payload,client,manifest)
    return version,folder,info,items


def extract_restore_archive(archive, staging, expected_name):
    import tarfile
    # Strictly reject special files and links for this initial restore implementation.
    with tarfile.open(archive,"r:gz") as tar:
        names=set()
        for member in tar:
            path=Path(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0]!=expected_name:
                raise AppError("Unsafe archive entry: "+member.name,409)
            if not (member.isdir() or member.isfile()) or getattr(member,"sparse",None):
                raise AppError("Archive contains links or unsupported special files",409)
            if str(path) in names:
                raise AppError("Duplicate archive entry",409)
            names.add(str(path))
        # tarfile's data filter strips ownership and mode bits; GNU tar preserves them
        # after the above validation, into a new private directory only.
    subprocess.run(["tar","--acls","--xattrs","--numeric-owner","-xzf",str(archive),"-C",str(staging)],check=True,timeout=TRANSFER_TIMEOUT)
    if not (staging/expected_name).is_dir():
        raise AppError("Archive root is not a directory",409)


def restore_runtime(job):
    client=DockerClient()
    runtime=job.get("runtime",[])
    if not runtime:
        return
    entry=runtime[0]
    cid=entry["id"]
    client.set_restart_policy(cid,entry["restart"])
    if entry["running"]:
        client.start_container(cid)
        deadline=time.monotonic()+HEALTH_TIMEOUT
        while time.monotonic()<deadline:
            state=client.inspect_container(cid).get("State") or {}
            if state.get("Running") and (state.get("Health") or {}).get("Status") in {None,"healthy"}:
                return
            time.sleep(2)
        raise AppError("Restored container did not become healthy",500)


def sync_restore_volume(source,target):
    if not source.is_dir() or source.is_symlink() or not target.is_dir() or target.is_symlink():
        raise AppError("Unsafe named volume restore path",409)
    assert_no_nested_mounts(target)
    subprocess.run(["rsync","-aHAX","--numeric-ids","--delete","--fsync","--",str(source)+"/",str(target)+"/"],check=True,timeout=TRANSFER_TIMEOUT)


def rollback_restore_job(job):
    client=DockerClient()
    if job.get("recreate") and job.get("create_pending"):
        found=find_container_by_name(job["container_name"])
        if found:
            cid=found["Id"]
            info=client.inspect_container(cid)
            if ((info.get("Config") or {}).get("Labels") or {}).get("vfe.restore.job")!=job["id"]:
                raise AppError("Cannot establish ownership of recreated container",409)
            client.set_restart_policy(cid,{"Name":"no","MaximumRetryCount":0})
            if (info.get("State") or {}).get("Running"): client.stop_container(cid)
            if (client.inspect_container(cid).get("State") or {}).get("Running"): raise AppError("Cannot stop recreated container",409)
            client.remove_container(cid)
        job["runtime"]=[]
    if job.get("runtime"):
        cid=job["runtime"][0]["id"]
        client.set_restart_policy(cid,{"Name":"no","MaximumRetryCount":0})
        if (client.inspect_container(cid).get("State") or {}).get("Running"):
            client.stop_container(cid)
        if (client.inspect_container(cid).get("State") or {}).get("Running"):
            raise AppError("Cannot confirm restore target stopped",409)
    for item in reversed(job.get("restore_entries",[])):
        local=host_to_local(item["source"])
        original=local.parent/item["original"]
        stage=local.parent/item["stage"]
        if item.get("volume"):
            if item.get("volume_snapshot_ready"):
                validate_restore_volume(client,item["volume"],item["source"])
                if not original.is_dir() or original.is_symlink():
                    raise AppError("Named volume recovery snapshot missing",409)
                sync_restore_volume(original,local)
            continue
        if original.exists():
            if original.is_symlink() or local.is_symlink():
                raise AppError("Unsafe rollback path",409)
            assert_no_nested_mounts(local)
            if local.exists():
                displaced=local.parent/(".vfe-restore-failed-"+job["id"]+"-"+item["index"])
                if displaced.exists():
                    raise AppError("Rollback displacement already exists",409)
                local.rename(displaced)
            original.rename(local)
        elif not item.get("existed",True):
            if item.get("installing") and local.exists():
                displaced=local.parent/(".vfe-restore-failed-"+job["id"]+"-"+item["index"])
                if displaced.exists(): raise AppError("Rollback displacement already exists",409)
                local.rename(displaced)
        elif not local.exists():
            raise AppError("Original restore storage is missing",409)
    if job.get("new_template"):
        target=destination_template_path(job["container_name"])
        if str(target)==job["new_template"] and target.exists():
            if job.get("new_template_sha256") and backup_digest(target)!=job["new_template_sha256"]:
                raise AppError("Recovered template changed; refusing rollback deletion",409)
            target.unlink()
    if job.get("replacement_old"):
        old=job["replacement_old"]
        current=client.inspect_container(old["id"])
        name=str(current.get("Name") or "").lstrip("/")
        if name not in {old["name"],old["saved_name"]} or (current.get("State") or {}).get("Running"):
            raise AppError("Preserved container changed during rollback",409)
        if name!=old["name"]:
            if find_container_by_name(old["name"]):
                raise AppError("Original container name occupied during rollback",409)
            client.rename_container(old["id"],old["name"])
        job["runtime"]=[old]
    restore_runtime(job)


def purge_restore_originals(job,client):
    """Post-commit cleanup only; never roll back restored data after deletion starts."""
    errors=[]
    for entry in job["restore_entries"]:
        if not entry["existed"] or entry.get("volume"):
            continue
        try:
            local=host_to_local(entry["source"])
            expected=".vfe-restore-original-"+job["id"]+"-"+entry["index"]
            original=local.parent/expected
            if entry["original"]!=expected or original.is_symlink() or not original.is_dir() or os.path.ismount(original):
                raise AppError("Unsafe or missing original recovery directory",409)
            assert_no_nested_mounts(original)
            for c in client.containers():
                info=client.inspect_container(c["Id"])
                for mount in info.get("Mounts",[]):
                    source=str(mount.get("Source") or "")
                    if agent_inspect(info) and (source,mount.get("Destination")) in {("/mnt","/host/mnt"),("/var/lib/docker/volumes","/host/var/lib/docker/volumes")}:
                        continue
                    if source.startswith("/") and paths_overlap(original,HOST_PREFIX/source.lstrip("/")):
                        raise AppError("Original recovery directory is used by a container",409)
            if not shutil.rmtree.avoids_symlink_attacks:
                raise AppError("Safe directory deletion unavailable",409)
            if entry.get("original_identity")!=[original.stat().st_dev,original.stat().st_ino]:
                raise AppError("Original recovery directory identity changed",409)
            entry["delete_started"]=True
            backup_save(job)
            shutil.rmtree(original)
            entry["deleted"]=True
            backup_save(job)
        except Exception as exc:
            errors.append(entry["source"]+": "+str(exc))
    return errors


def permanent_replacement_cleanup(job,client):
    old=job["replacement_old"]
    current=client.inspect_container(old["id"])
    if str(current.get("Name") or "").lstrip("/")!=old["saved_name"] or (current.get("State") or {}).get("Running"):
        raise AppError("Preserved container changed; refusing deletion",409)
    if ((current.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name")!="no":
        raise AppError("Preserved container restart policy changed",409)
    new=client.inspect_container(job["created_container"])
    if str(new.get("Name") or "").lstrip("/")!=old["name"] or ((new.get("Config") or {}).get("Labels") or {}).get("vfe.restore.job")!=job["id"] or (new.get("State") or {}).get("Running"):
        raise AppError("Replacement identity or stopped state changed",409)
    for c in client.containers():
        if c["Id"]==old["id"]:
            continue
        info=client.inspect_container(c["Id"])
        mode=str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        ref=mode.split(":",1)[1].lstrip("/") if mode.startswith("container:") else ""
        if ref and (ref==old["saved_name"] or old["id"].startswith(ref)):
            raise AppError("Another container depends on preserved container",409)
    job["old_removal_started"]=True
    backup_save(job)
    client.remove_container(old["id"])
    if find_container_by_name(old["saved_name"]):
        raise AppError("Removal of previous container not confirmed",409)
    job["old_removed"]=True
    backup_save(job)
    return purge_restore_originals(job,client)


def recovered_unraid_xml(xml_text,info,manifest,name):
    """Regenerate explicit mappings; never carry stale opaque Docker CLI arguments."""
    root=ET.fromstring(xml_text)
    if root.tag!="Container":
        raise AppError("Invalid archived Unraid template",409)
    host=info.get("HostConfig") or {}
    for tag in ("ExtraParams","PostArgs","Requires"):
        if (root.findtext(tag) or "").strip():
            raise AppError("Template contains custom arguments or requirements; manual review required",409)
    image=info.get("_restore_repository") or manifest.get("image")
    if not isinstance(image,str) or not image:
        raise AppError("Missing original repository reference",409)
    for tag,value in {"Name":name,"Repository":image,"Network":host.get("NetworkMode") or "bridge","MyIP":info.get("_restore_ipv4",""),"WebUI":recovered_webui(root,info),"TemplateURL":"","Privileged":str(bool(host.get("Privileged"))).lower()}.items():
        node=root.find(tag)
        if node is None:
            node=ET.SubElement(root,tag)
        node.text=value
    # Remove legacy mapping blocks as well as modern Config entries.
    for node in list(root):
        if node.tag in {"Networking","Data","Environment"} or (node.tag=="Config" and node.get("Type") in {"Path","Port","Variable"}):
            root.remove(node)
    def config(kind,target,value,mode,mask="false"):
        node=ET.SubElement(root,"Config",{"Name":target,"Target":target,"Default":"" if mask=="true" else value,"Mode":mode,"Description":"Recovered configuration","Type":kind,"Display":"always","Required":"false","Mask":mask})
        node.text=value
    for mount in info.get("Mounts",[]):
        if mount.get("Type") not in {"bind","volume"}:
            raise AppError("Unsupported template mount; manual review required",409)
        dep=backup_runtime_dependency(mount)
        value=mount.get("Name") if mount.get("Type")=="volume" else mount["Source"]
        mode=dep["restore_mode"] if dep else (mount.get("Mode") or ("rw" if mount.get("RW",True) else "ro"))
        config("Path",mount["Destination"],value,mode)
    for key,bindings in (host.get("PortBindings") or {}).items():
        target,protocol=key.split("/",1)
        if len(bindings or [])!=1 or bindings[0].get("HostIp","") not in {"","0.0.0.0"}:
            raise AppError("Complex port binding requires manual template review",409)
        config("Port",target,str(bindings[0]["HostPort"]),protocol)
    for variable in (info.get("Config") or {}).get("Env") or []:
        key,sep,value=variable.partition("=")
        if not sep or not key:
            raise AppError("Unsupported environment entry",409)
        config("Variable",key,value,"","false")
    return minidom.parseString(ET.tostring(root,encoding="utf-8")).toprettyxml(indent="  ")


def install_recovered_template(job,folder,info,manifest,name):
    if info.get("_restore_networks"):
        return "Multi-network configuration requires manual Unraid template review; no incomplete XML generated"
    archive=safe_backup_child(folder,"my-"+backup_component(manifest["container_name"])+".xml")
    if not archive.is_file():
        return "Archived XML unavailable; manual template creation required"
    try:
        xml=recovered_unraid_xml(archive.read_text(),info,manifest,name)
    except (AppError,ET.ParseError) as exc:
        return "Template not generated: "+str(exc)
    target=destination_template_path(name)
    # Do not replace an existing Unraid template automatically. Keep a private
    # candidate for review instead; it may contain environment secrets.
    if target.exists():
        private=backup_root()/("template-"+job["id"]+".xml")
        fd=os.open(private,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            stream.write(xml)
            stream.flush()
            os.fsync(stream.fileno())
        return "Existing XML retained; regenerated candidate stored at "+str(private)
    target.parent.mkdir(parents=True,exist_ok=True)
    digest=hashlib.sha256(xml.encode()).hexdigest()
    job["new_template"]=str(target)
    job["new_template_sha256"]=digest
    backup_save(job)
    # Exclusive creation prevents overwriting a template created concurrently.
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as stream:
        stream.write(xml)
        stream.flush()
        os.fsync(stream.fileno())
    return "Recovered Unraid template installed: "+target.name


def restore_worker(job,payload):
    import fcntl
    lock=None
    try:
        lock=open("/host/var/lock/backup-unraid.lock","a")
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        job["status"]="running"
        backup_progress(job,"preflight","Validating backup and destination")
        confirm_backup_restore_destination(payload)
        version,folder,info,items=restore_plan(payload)
        if job.get("remote_request_id") and (not info.get("_restore_recreate") or any(x["existed"] for x in items)):
            raise AppError("Remote destination is no longer unused",409)
        require_restore_comparison(payload,restore_comparison(version,folder,info,items))
        require_restore_storage_approval(payload,info,items)
        recreate=info.get("_restore_recreate",False)
        cross_server=info.get("_restore_cross_server",False)
        if cross_server and payload.get("cross_server_confirmed") is not True:
            raise AppError("Cross-server recovery requires explicit approval",409)
        manifest=verify_backup_folder(folder)
        cid=info["Id"] if not recreate else ""
        replace_id=info.get("_restore_replace_id")
        client=DockerClient()
        if recreate:
            if any(m.get("Source")=="/var/run/docker.sock" for m in info.get("Mounts",[])) and payload.get("socket_confirmed") is not True:
                raise AppError("Docker socket reconnection requires explicit approval",409)
            if any((backup_runtime_dependency(m) or {}).get("kind")=="kernel_modules" for m in info.get("Mounts",[])) and payload.get("modules_confirmed") is not True:
                raise AppError("Read-only kernel module reconnection requires explicit approval",409)
            backup_progress(job,"image","Recovering exact Docker image")
            recreate_image(client,manifest,folder)
        alternate=info.get("_restore_alternate",False)
        target_name=info.get("_restore_target_name",manifest["container_name"])
        if alternate and payload.get("alternate_confirmed") is not True:
            raise AppError("Confirm alternate recovery",409)
        job.update(status="running",phase="staging",restore_entries=[],runtime=[],recreate=recreate,container_name=target_name)
        backup_save(job)
        for i,item in enumerate(items):
            backup_progress(job,"staging","Extracting "+item["source"],i,len(items))
            local=host_to_local(item["source"])
            if item.get("volume"):
                validate_restore_volume(client,item["volume"],item["source"])
            token=job["id"]+"-"+str(i)
            stage=local.parent/(".vfe-restore-stage-"+token)
            original=local.parent/(".vfe-restore-original-"+token)
            if stage.exists() or original.exists():
                raise AppError("Restore staging collision",409)
            local.parent.mkdir(parents=True,exist_ok=True)
            stage.mkdir(mode=0o700)
            job["restore_entries"].append({"source":item["source"],"stage":stage.name,"original":original.name,"index":str(i),"existed":item["existed"],"installing":False,"volume":item.get("volume")})
            backup_save(job)
            archive=folder
            for part in Path(item["archive"]).parts:
                archive=safe_backup_child(archive,part)
            extract_restore_archive(archive,stage,item.get("archive_root",local.name))
            if item.get("archive_root",local.name)!=local.name:
                (stage/item["archive_root"]).rename(stage/local.name)
        # Re-run preflight after extraction, before any live storage mutation.
        fresh_version,fresh_folder,fresh_info,fresh_items=restore_plan(payload)
        if job.get("remote_request_id") and (not fresh_info.get("_restore_recreate") or any(x["existed"] for x in fresh_items)):
            raise AppError("Remote destination is no longer unused",409)
        require_restore_comparison(payload,restore_comparison(fresh_version,fresh_folder,fresh_info,fresh_items))
        require_restore_storage_approval(payload,fresh_info,fresh_items)
        if fresh_info.get("_restore_recreate")!=recreate or (not recreate and fresh_info.get("Id")!=cid) or fresh_info.get("_restore_replace_id")!=replace_id or fresh_items!=items or fresh_info.get("_restore_network_id")!=info.get("_restore_network_id") or fresh_info.get("_restore_ipv4")!=info.get("_restore_ipv4") or fresh_info.get("_restore_create_network")!=info.get("_restore_create_network") or fresh_info.get("_restore_networks")!=info.get("_restore_networks") or ((alternate or info.get("_restore_network_id")) and fresh_info["HostConfig"]["PortBindings"]!=info["HostConfig"]["PortBindings"]):
            raise AppError("Restore destination changed during preparation; retry preflight",409)
        if info.get("_restore_create_network"):
            backup_progress(job,"network","Creating approved destination bridge network")
            config=plan_restore_bridge_creation(client,payload["restore_create_network"])
            if config!=info["_restore_create_network"]:
                raise AppError("Network creation plan changed",409)
            config["Labels"]={"vfe.restore.job":job["id"]}
            job["created_network_name"]=config["Name"]
            backup_save(job)
            created=client.create_network(config)
            found=client.inspect_network(config["Name"])
            if not found or found.get("Id")!=created.get("Id") or (found.get("Labels") or {}).get("vfe.restore.job")!=job["id"]:
                raise AppError("Cannot verify created network ownership",409)
            job["created_network_id"]=found["Id"]
            info["_restore_network_id"]=found["Id"]
            backup_save(job)
        backup_progress(job,"stopping","Preparing target container")
        if replace_id:
            old_name="vfe-restore-old-"+job["id"]
            if find_container_by_name(old_name):
                raise AppError("Preserved container name collision",409)
            job["replacement_old"]={**fresh_info["_restore_replace_runtime"],"name":target_name,"saved_name":old_name}
            backup_save(job)
            client.set_restart_policy(replace_id,{"Name":"no","MaximumRetryCount":0})
            if (client.inspect_container(replace_id).get("State") or {}).get("Running"):
                client.stop_container(replace_id)
            if (client.inspect_container(replace_id).get("State") or {}).get("Running"):
                raise AppError("Original container did not stop",409)
            client.rename_container(replace_id,old_name)
        elif not recreate:
            job["runtime"]=[{"id":cid,"running":bool((info.get("State") or {}).get("Running")),"restart":(info.get("HostConfig") or {}).get("RestartPolicy") or {"Name":"no"}}]
            backup_save(job)
            client.set_restart_policy(cid,{"Name":"no","MaximumRetryCount":0})
            if (client.inspect_container(cid).get("State") or {}).get("Running"):
                client.stop_container(cid)
            if (client.inspect_container(cid).get("State") or {}).get("Running"):
                raise AppError("Restore target did not stop",409)
        elif find_container_by_name(target_name):
            raise AppError("Container name became occupied",409)
        backup_progress(job,"restoring","Installing verified data")
        for index,entry in enumerate(job["restore_entries"]):
            backup_progress(job,"restoring","Replacing "+entry["source"],index,len(job["restore_entries"]))
            local=host_to_local(entry["source"])
            assert_no_nested_mounts(local)
            if entry.get("volume"):
                validate_restore_volume(client,entry["volume"],entry["source"])
                for user in volume_container_users(entry["volume"]):
                    if user["id"]!=cid:
                        raise AppError("Named volume is used by another container: "+user["name"],409)
            if local.exists()!=entry["existed"] or local.is_symlink():
                raise AppError("Restore path changed during staging",409)
            if (local.parent/entry["original"]).exists() or (local.parent/entry["original"]).is_symlink():
                raise AppError("Recovery directory collision",409)
            entry["installing"]=True
            backup_save(job)
            if entry.get("volume"):
                original=local.parent/entry["original"]
                copy_snapshot(local,original)
                entry["volume_snapshot_ready"]=True
                backup_save(job)
                sync_restore_volume(local.parent/entry["stage"]/local.name,local)
            else:
                if local.exists():
                    entry["original_identity"]=[local.stat().st_dev,local.stat().st_ino]
                    backup_save(job)
                    local.rename(local.parent/entry["original"])
                (local.parent/entry["stage"]/local.name).rename(local)
        if recreate:
            for mapping in info.get("_restore_networks",{}).values():
                network=client.inspect_network(mapping["name"])
                if not network or network.get("Id")!=mapping["id"] or network.get("Driver")!="bridge":
                    raise AppError("Mapped network changed before creation",409)
            if info.get("_restore_network_id"):
                network=client.inspect_network(info["HostConfig"]["NetworkMode"])
                if not network or network.get("Id")!=info["_restore_network_id"]:
                    raise AppError("Destination network changed before creation",409)
                if info.get("_restore_ipv4"):
                    validate_restore_static_ipv4(client,network,info["_restore_ipv4"])
            job["phase"]="recreating"
            job["create_pending"]=True
            backup_save(job)
            reference=info.get("_restore_repository")
            tagged=client.inspect_image(reference) if reference and not IMAGE_ID_RE.fullmatch(reference) else None
            if tagged and tagged.get("Id")==manifest["image_id"]:
                info["_restore_verified_reference"]=reference
            cid=client.create_container(target_name,recreate_payload(info,manifest,job["id"]))
            job["created_container"]=cid
            backup_save(job)
            observed=client.inspect_container(cid)
            if observed.get("Image")!=manifest["image_id"]:
                raise AppError("Created container image differs from exact backup image",409)
            expected_mounts={(m.get("Source"),m.get("Destination")) for m in info.get("Mounts",[])}
            actual_mounts={(m.get("Source"),m.get("Destination")) for m in observed.get("Mounts",[])}
            if not expected_mounts<=actual_mounts:
                raise AppError("Created container is missing expected mount mappings",409)
            record_restored_configuration(job,restored_configuration_report(info,observed,manifest,target_name))
            verify_recreated_config(info,observed)
            job["configuration_note"]="Exact image, expected mounts, environment values, published ports and resource limits verified"
            backup_save(job)
            if info.get("_restore_networks"):
                observed=client.inspect_container(cid)
                endpoints=(observed.get("NetworkSettings") or {}).get("Networks") or {}
                expected={v["name"]:v["id"] for v in info["_restore_networks"].values()}
                if set(endpoints)!=set(expected) or any(endpoints[name].get("NetworkID") not in {"",None,nid} for name,nid in expected.items()):
                    raise AppError("Docker did not retain the requested network attachments",409)
                job["restored_networks"]=expected
                backup_save(job)
            job["runtime"]=[{"id":cid,"running":bool(manifest.get("running")) and not cross_server and not alternate and not replace_id and not info.get("_restore_network_id"),"restart":{"Name":"no","MaximumRetryCount":0} if cross_server or alternate or replace_id or info.get("_restore_network_id") else ((info.get("HostConfig") or {}).get("RestartPolicy") or {"Name":"no"})}]
            if cross_server:
                job["recovery_note"]="Recovered container is stopped with restart disabled. Confirm original source is fenced before manually starting. Unraid autostart must remain disabled."
            backup_save(job)
        backup_progress(job,"validating","Recovering runtime and checking health")
        if cross_server and not recreate:
            client.set_restart_policy(cid,{"Name":"no","MaximumRetryCount":0})
            if (client.inspect_container(cid).get("State") or {}).get("Running"):
                raise AppError("Destination container unexpectedly running",409)
            job["recovery_note"]="Existing destination container configuration retained; restored data installed. Container remains stopped with restart disabled. Fence original source and disable Unraid autostart before startup."
        else:
            restore_runtime(job)
        if recreate and not alternate and not replace_id and not info.get("_restore_network_id") and not payload.get("configuration_edits") and not payload.get("restore_template_socket") and not payload.get("adapt_host_metadata"):
            template=safe_backup_child(folder,"my-"+backup_component(manifest["container_name"])+".xml")
            target=destination_template_path(manifest["container_name"])
            if template.exists() and not target.exists():
                job["new_template"]=str(target)
                backup_save(job)
                save_unraid_template(manifest["container_name"],template.read_text())
            elif template.exists():
                job["template_note"]="Existing Unraid template retained"
        if recreate and (alternate or replace_id or info.get("_restore_network_id") or payload.get("configuration_edits") or payload.get("restore_template_socket") or payload.get("adapt_host_metadata")):
            backup_progress(job,"template","Regenerating Unraid template")
            job["template_note"]=install_recovered_template(job,folder,info,manifest,target_name)
        if replace_id:
            job["recovery_note"]="Replacement created stopped. Original container preserved as "+job["replacement_old"]["saved_name"]+" with restart disabled; do not start it against restored storage. Original appdata retained separately. Review template status. Fence original source and disable Unraid autostart before startup."
        if alternate:
            job["recovery_note"]="Alternate container created stopped with selected port mappings (if any). Original container and data unchanged. Verify host port availability and dependencies before startup. Review template status."
        job["preserved_paths"]=[destination_host_path(host_to_local(e["source"]).parent/e["original"]) for e in job["restore_entries"] if e["existed"]]
        job.update(status="completed",phase="completed",runtime=[],detail="Restore finished",units_done=None,units_total=None)
        if replace_id and payload.get("permanent_replace") is True:
            job.update(status="running",phase="cleanup",detail="Replacement committed; removing approved previous container and data",restore_committed=True)
            backup_save(job)
            errors=permanent_replacement_cleanup(job,client)
            job["preserved_paths"]=[destination_host_path(host_to_local(e["source"]).parent/e["original"]) for e in job["restore_entries"] if e["existed"] and not e.get("deleted")]
            job["deleted_original_paths"]=[e["source"] for e in job["restore_entries"] if e.get("deleted")]
            job["recovery_note"]="Previous container removed. Replacement remains stopped; verify configuration and fence original source before startup. Review template status."
            job.update(status="completed",phase="completed",detail="Permanent replacement completed" if not errors else "Replacement completed; original data cleanup incomplete",cleanup_errors=errors)
        elif cross_server and payload.get("existing_storage_policy")=="delete":
            job.update(status="running",phase="cleanup",detail="Restore committed; deleting approved original directories",restore_committed=True)
            backup_save(job)
            errors=purge_restore_originals(job,client)
            job["preserved_paths"]=[destination_host_path(host_to_local(e["source"]).parent/e["original"]) for e in job["restore_entries"] if e["existed"] and not e.get("deleted")]
            job["deleted_original_paths"]=[e["source"] for e in job["restore_entries"] if e.get("deleted")]
            job.update(status="completed",phase="completed",detail="Restore finished; original data deletion completed" if not errors else "Restore finished; original data cleanup incomplete",cleanup_errors=errors)
    except Exception as exc:
        if job.get("restore_committed"):
            job.update(status="recovery_required",phase="cleanup_interrupted",error=str(exc))
            return
        try:
            backup_progress(job,"recovering","Attempting restore rollback")
            rollback_restore_job(job)
            job.update(status="failed",phase="rolled_back",runtime=[],error=str(exc))
        except Exception as recovery:
            job.update(status="recovery_required",phase="recovery_required",error=str(exc),recovery_errors=[str(recovery)])
    finally:
        backup_save(job)
        if lock:
            lock.close()


def group_restore_order(manifests):
    by_id={m["container_id"]:m for m in manifests}
    if len(by_id)!=len(manifests) or len({m["container_name"] for m in manifests})!=len(manifests):
        raise AppError("Duplicate group member",409)
    ordered=[]
    visiting=set()
    visited=set()
    def visit(cid):
        if cid not in by_id or cid in visiting:
            raise AppError("Missing or circular group dependency",409)
        if cid in visited:
            return
        visiting.add(cid)
        provider=by_id[cid].get("network_provider")
        if provider:
            visit(provider)
        visiting.remove(cid)
        visited.add(cid)
        ordered.append(cid)
    for cid in sorted(by_id):
        visit(cid)
    return ordered


def plan_group_restore(payload):
    catalog=backup_catalog(str(payload.get("root") or ""))
    chosen=[v for v in catalog if v["id"]==payload.get("id") and v["path"]==payload.get("path")]
    if len(chosen)!=1:
        raise AppError("Backup version not found",404)
    first=chosen[0]
    folder=host_to_local(first["path"])
    group=safe_backup_child(safe_backup_child(folder.parent.parent,"_backup_groups"),folder.name+".json")
    data=json.loads(group.read_text())
    if data.get("format")!="vfe-backup-group" or data.get("group_id")!=first["group_id"]:
        raise AppError("Invalid group manifest",409)
    if data.get("partial"):
        raise AppError("Group recovery requires a complete backup; use eligible individual archives",409)
    versions=data.get("versions",[])
    if not isinstance(versions,list) or not 2<=len(versions)<=100:
        raise AppError("Group restore requires a complete multi-container backup",409)
    members={}
    storage=[]
    for v in versions:
        matches=[x for x in catalog if x["id"]==v["id"] and x["path"]==v["path"] and x["group_id"]==first["group_id"] and x["server_id"]==first["server_id"]]
        if len(matches)!=1:
            raise AppError("Group backup member missing",409)
        v=matches[0]
        path=host_to_local(v["path"])
        if path.parent.parent!=folder.parent.parent or path.name!=folder.name:
            raise AppError("Group backup paths differ",409)
        m=verify_backup_folder(path)
        provider=m.get("network_provider")
        _,_,info,items=restore_plan({"root":payload["root"],"id":v["id"],"path":v["path"]},group_provider=bool(provider))
        if not info["_restore_recreate"]:
            raise AppError("Group recovery requires all container names to be unused",409)
        mode=str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        if bool(provider)!=mode.startswith("container:"):
            raise AppError("Network dependency metadata missing or inconsistent",409)
        for item in items:
            local=host_to_local(item["source"])
            if local.exists():
                raise AppError("Group recovery requires unused bind directories: "+item["source"],409)
            if item.get("volume") or any(paths_overlap(local,p) for p in storage):
                raise AppError("Group recovery requires independent bind storage",409)
            storage.append(local)
        if m["container_id"] in members:
            raise AppError("Duplicate group member",409)
        members[m["container_id"]]=(m,path,info,items)
    order=group_restore_order([x[0] for x in members.values()])
    return [members[cid] for cid in order]


def group_restore_rollback(job,client):
    """Undo only objects proven to belong to this transaction; retain recovered files."""
    intents=job.get("group_create_intents",[])
    owned={}
    for name in intents:
        found=find_container_by_name(name)
        if not found:
            continue
        cid=found["Id"]
        info=client.inspect_container(cid)
        if ((info.get("Config") or {}).get("Labels") or {}).get("vfe.restore.job")!=job["id"]:
            raise AppError("Group rollback ownership conflict: "+name,409)
        if (info.get("State") or {}).get("Running"):
            raise AppError("Group member was started externally: "+name,409)
        owned[name]=cid
    # Refuse to remove a provider that has acquired an unrelated consumer.
    for c in client.containers():
        if c["Id"] in owned.values():
            continue
        info=client.inspect_container(c["Id"])
        mode=str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        if mode.startswith("container:"):
            ref=mode.split(":",1)[1].lstrip("/")
            if any(ref and (ref==name or cid.startswith(ref)) for name,cid in owned.items()):
                raise AppError("External network consumer prevents rollback",409)
    for name in reversed(intents):
        if name not in owned:
            continue
        cid=owned[name]
        info=client.inspect_container(cid)
        if (info.get("State") or {}).get("Running") or ((info.get("Config") or {}).get("Labels") or {}).get("vfe.restore.job")!=job["id"]:
            raise AppError("Group member changed during rollback",409)
        client.remove_container(cid)
        if find_container_by_name(name):
            raise AppError("Group member removal not confirmed: "+name,409)
        job.setdefault("group_removed",[]).append(cid)
        backup_save(job)
    for index,entry in reversed(list(enumerate(job.get("group_storage",[])))):
        if not entry.get("installing"):
            continue
        local=host_to_local(entry["source"])
        stage=local.parent/(".vfe-restore-group-"+job["id"]+"-"+str(index))
        if str(stage)!=entry["stage"] or stage.is_symlink() or not stage.is_dir():
            raise AppError("Group rollback staging directory changed",409)
        target=stage/local.name
        if target.is_symlink():
            raise AppError("Unsafe group rollback staging path",409)
        if target.exists():
            if local.exists():
                raise AppError("Both live and staged storage exist; inspect manually",409)
            continue
        if not local.is_dir() or local.is_symlink() or os.path.ismount(local):
            raise AppError("Group installed storage missing or unsafe",409)
        if entry.get("identity")!=[local.stat().st_dev,local.stat().st_ino]:
            raise AppError("Group installed storage identity changed",409)
        assert_no_nested_mounts(local)
        assert_no_nested_mounts(stage)
        for c in client.containers():
            info=client.inspect_container(c["Id"])
            for mount in info.get("Mounts",[]):
                source=str(mount.get("Source") or "")
                if agent_inspect(info) and (source,mount.get("Destination")) in {("/mnt","/host/mnt"),("/var/lib/docker/volumes","/host/var/lib/docker/volumes")}:
                    continue
                if source.startswith("/") and paths_overlap(local,HOST_PREFIX/source.lstrip("/")):
                    raise AppError("Group storage acquired a container user",409)
        local.rename(target)
        entry["rolled_back"]=True
        backup_save(job)
    return True


def group_restore_worker(job,payload):
    import fcntl
    lock=None
    try:
        lock=open("/host/var/lock/backup-unraid.lock","a")
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        job["status"]="running"
        backup_progress(job,"preflight","Verifying complete group")
        confirm_backup_restore_destination(payload)
        members=plan_group_restore(payload)
        require_restore_comparison(payload,group_restore_comparison(members))
        if any(backup_runtime_dependency(mount) for _,_,info,_ in members for mount in info.get("Mounts",[])) and payload.get("runtime_confirmed") is not True:
            raise AppError("Confirm host runtime dependencies",409)
        client=DockerClient()
        # All images and archives are staged before creating any container.
        staged=[]
        for index,(m,folder,info,items) in enumerate(members):
            backup_progress(job,"staging","Preparing "+m["container_name"],index,len(members))
            recreate_image(client,m,folder)
            for item in items:
                local=host_to_local(item["source"])
                local.parent.mkdir(parents=True,exist_ok=True)
                stage=local.parent/(".vfe-restore-group-"+job["id"]+"-"+str(len(staged)))
                stage.mkdir(mode=0o700)
                entry={"source":item["source"],"stage":str(stage),"installed":False}
                staged.append(entry)
                job["group_storage"]=staged
                backup_save(job)
                archive=folder
                for part in Path(item["archive"]).parts:
                    archive=safe_backup_child(archive,part)
                extract_restore_archive(archive,stage,local.name)
        fresh=plan_group_restore(payload)
        require_restore_comparison(payload,group_restore_comparison(fresh))
        if [(m,info,items) for m,_,info,items in fresh]!=[(m,info,items) for m,_,info,items in members]:
            raise AppError("Group destination changed during staging",409)
        for entry in staged:
            local=host_to_local(entry["source"])
            if local.exists():
                raise AppError("Destination storage became occupied",409)
            source=Path(entry["stage"])/local.name
            entry["identity"]=[source.stat().st_dev,source.stat().st_ino]
            entry["installing"]=True
            backup_save(job)
            source.rename(local)
            entry["installed"]=True
            backup_save(job)
        new_ids={}
        for index,(m,folder,info,items) in enumerate(members):
            backup_progress(job,"recreating","Creating stopped "+m["container_name"],index,len(members))
            if find_container_by_name(m["container_name"]):
                raise AppError("Container name became occupied",409)
            config=recreate_payload(info,m,job["id"])
            if m.get("network_provider"):
                config["HostConfig"]["NetworkMode"]="container:"+new_ids[m["network_provider"]]
            job.setdefault("group_create_intents",[]).append(m["container_name"])
            backup_save(job)
            cid=client.create_container(m["container_name"],config)
            new_ids[m["container_id"]]=cid
            job.setdefault("group_created",[]).append({"name":m["container_name"],"id":cid})
            backup_save(job)
            observed=client.inspect_container(cid)
            record_restored_configuration(job,restored_configuration_report(info,observed,m,m["container_name"],config["HostConfig"]["NetworkMode"]))
            if (observed.get("State") or {}).get("Running"):
                raise AppError("Unexpected running group member",409)
        job.update(status="completed",phase="completed",detail="Group recreated stopped; start provider first after fencing original source",units_done=None,units_total=None)
    except Exception as exc:
        try:
            if job.get("group_storage") or job.get("group_create_intents"):
                backup_progress(job,"recovering","Rolling back owned stopped group members")
                group_restore_rollback(job,DockerClient())
                job.update(status="rolled_back",phase="rolled_back",detail="Owned containers removed; recovered data retained in staging",error=str(exc))
            else:
                job.update(status="failed",phase="failed",error=str(exc))
        except Exception as recovery:
            job.update(status="recovery_required",phase="recovery_required",error=str(exc),recovery_errors=[str(recovery)])
    finally:
        backup_save(job)
        if lock:
            lock.close()


def confirm_backup_restore_destination(payload):
    local=public_server_info()
    if payload.get("destination_server_id")!=local["server_id"]:
        raise AppError("Confirm this server as restore destination. Remote restores must be started from the destination WebUI.",409)
    return {"destination_server_id":local["server_id"],"destination_server_name":local["server_name"]}


def start_group_restore(payload):
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("Another operation is active or requires recovery",409)
        if payload.get("confirmed") is not True:
            raise AppError("Group recovery requires explicit confirmation",400)
        destination=confirm_backup_restore_destination(payload)
        members=plan_group_restore(payload)
        require_restore_comparison(payload,group_restore_comparison(members))
        if any(backup_runtime_dependency(mount) for _,_,info,_ in members for mount in info.get("Mounts",[])) and payload.get("runtime_confirmed") is not True:
            raise AppError("Confirm host runtime dependencies",409)
        job={**destination,"backup_origin_server_name":members[0][0]["server_name"],"id":str(uuid.uuid4()),"type":"restore","created_at":utc_now(),"status":"queued","phase":"queued","runtime":[],"container_names":[m["container_name"] for m,_,_,_ in members]}
        backup_save(job)
        threading.Thread(target=group_restore_worker,args=(job,copy.deepcopy(payload)),daemon=True).start()
        return job


def restored_configuration_report(info,observed,manifest,name,network_mode=None):
    """Only field names and outcomes are persisted; never environment values."""
    expected=info.get("Config") or {}
    actual=observed.get("Config") or {}
    host=info.get("HostConfig") or {}
    actual_host=observed.get("HostConfig") or {}
    def ports(h):
        return {k:sorted((str(b.get("HostIp") or "0.0.0.0"),str(b.get("HostPort") or "")) for b in v) for k,v in (h.get("PortBindings") or {}).items() if v}
    def env(values):
        return dict(v.split("=",1) for v in values or [] if "=" in v)
    def mounts(values,planned=False):
        result=[]
        for m in values:
            dep=backup_runtime_dependency(m) if planned else None
            mode=dep["restore_mode"] if dep else (m.get("Mode") or ("rw" if m.get("RW",True) else "ro"))
            # Docker may append propagation flags; compare access separately.
            writable="ro" not in mode.split(",")
            result.append((m.get("Source"),m.get("Destination"),m.get("Type"),writable))
        return set(result)
    checks={}
    def check(label,ok):
        checks[label]="matched" if ok else "mismatch"
    check("Container name",str(observed.get("Name") or "").lstrip("/")==name)
    check("Exact image",observed.get("Image")==manifest["image_id"])
    check("Mount mappings and access",mounts(info.get("Mounts",[]),True)<=mounts(observed.get("Mounts",[])))
    check("Environment values",all(env(actual.get("Env")).get(k)==v for k,v in env(expected.get("Env")).items()))
    check("Published ports",ports(host)==ports(actual_host))
    check("Declared service ports",set(expected.get("ExposedPorts") or {})<=set(actual.get("ExposedPorts") or {}))
    check("Runtime dependencies",all(d in restore_dependency_view(observed) for d in restore_dependency_view(info)))
    mode=network_mode or host.get("NetworkMode","bridge")
    observed_mode=actual_host.get("NetworkMode","bridge")
    check("Network mode",observed_mode==mode or {observed_mode,mode}=={"default","bridge"})
    for label,field in (("Privileged mode","Privileged"),("Read-only root filesystem","ReadonlyRootfs")):
        check(label,bool(host.get(field))==bool(actual_host.get(field)))
    for label,field in (("CPU shares","CpuShares"),("CPU limit","NanoCpus"),("Memory limit","Memory")):
        check(label,(host.get(field) or 0)==(actual_host.get(field) or 0))
    for label,field in (("User","User"),("Working directory","WorkingDir"),("Entrypoint","Entrypoint"),("Command","Cmd")):
        if expected.get(field) is not None:
            check(label,(expected.get(field) or "")==(actual.get(field) or ""))
    for label,field in (("Added capabilities","CapAdd"),("Dropped capabilities","CapDrop"),("Security options","SecurityOpt")):
        if host.get(field):
            check(label,sorted(host[field])==sorted(actual_host.get(field) or []))
    if info.get("_restore_network_id"):
        endpoints=(observed.get("NetworkSettings") or {}).get("Networks") or {}
        names={v["name"] for v in info["_restore_networks"].values()} if info.get("_restore_networks") else {host["NetworkMode"]}
        check("Network attachments",set(endpoints)==names)
        if info.get("_restore_ipv4"):
            endpoint=endpoints.get(host["NetworkMode"],{})
            check("Configured static IPv4",(endpoint.get("IPAMConfig") or {}).get("IPv4Address")==info["_restore_ipv4"])
    check("Stopped before startup",not (observed.get("State") or {}).get("Running"))
    check("Restart disabled before startup",((actual_host.get("RestartPolicy") or {}).get("Name") or "no")=="no")
    return {"container":name,"checks":checks,"runtime_health":"not_tested"}


def record_restored_configuration(job,report):
    reports=job.setdefault("configuration_reports",[])
    reports[:]=[r for r in reports if r["container"]!=report["container"]]
    reports.append(report)
    backup_save(job)
    mismatches=[k for k,v in report["checks"].items() if v=="mismatch"]
    if mismatches:
        raise AppError("Recovered configuration mismatch: "+", ".join(mismatches),409)


def verify_recreated_config(info,observed):
    expected=info.get("Config") or {}
    actual=observed.get("Config") or {}
    def env_map(values):
        return dict(v.split("=",1) for v in values or [] if "=" in v)
    actual_env=env_map(actual.get("Env"))
    if any(actual_env.get(k)!=v for k,v in env_map(expected.get("Env")).items()):
        raise AppError("Recovered environment configuration differs from approved settings",409)
    host=info.get("HostConfig") or {}
    actual_host=observed.get("HostConfig") or {}
    def ports(h):
        return {k:sorted((str(b.get("HostIp") or "0.0.0.0"),str(b.get("HostPort") or "")) for b in v) for k,v in (h.get("PortBindings") or {}).items() if v}
    if ports(host)!=ports(actual_host):
        raise AppError("Recovered port bindings differ from approved settings",409)
    for field in ("CpuShares","NanoCpus","Memory"):
        if (host.get(field) or 0)!=(actual_host.get(field) or 0):
            raise AppError("Recovered resource limit differs: "+field,409)


def restore_service_ports(info):
    config=info.get("Config") or {}
    host=info.get("HostConfig") or {}
    return sorted(k for k in set(config.get("ExposedPorts") or {})|set(host.get("PortBindings") or {})|set(info.get("_restore_selectable_ports") or []) if re.fullmatch(r"[0-9]{1,5}/(?:tcp|udp|sctp)",k) and 1<=int(k.split("/")[0])<=65535)


def restore_dependency_view(info):
    return sorted([{"kind":d["kind"],"source":d["source"],"target":d["target"],"mode":d["restore_mode"]} for m in info.get("Mounts",[]) if (d:=backup_runtime_dependency(m))],key=lambda d:d["target"])


def recovered_webui(root,info):
    # Only reuse a recognizable archived HTTP(S) WebUI port, never guess a protocol.
    old=(root.findtext("WebUI") or "").strip()
    match=re.fullmatch(r"(https?)://\[IP\]:\[PORT:([0-9]{1,5})\](/[^\s<>]*)?",old)
    if not match:
        return ""
    scheme,port,path=match.groups()
    if port+"/tcp" not in restore_service_ports(info):
        return ""
    host=info.get("HostConfig") or {}
    driver=info.get("_restore_network_driver")
    bindings=(host.get("PortBindings") or {}).get(port+"/tcp") or []
    if driver in {"ipvlan","macvlan"} or host.get("NetworkMode")=="host":
        return scheme+"://[IP]:"+port+(path or "")
    if len(bindings)==1 and bindings[0].get("HostPort") and bindings[0].get("HostIp","") in {"","0.0.0.0"}:
        return old
    return ""


def restore_configuration_view(info,name=None,repository=None,planned=False):
    config=info.get("Config") or {}
    host=info.get("HostConfig") or {}
    networks=(info.get("NetworkSettings") or {}).get("Networks") or {}
    attachments=info.get("_restore_networks")
    return {
        "Name":name or str(info.get("Name") or "").lstrip("/"),
        "Repository":repository or config.get("Image") or "",
        "Exact image ID":info.get("Image") or "",
        "Network mode":host.get("NetworkMode","bridge"),
        "Network attachments":sorted(v["name"] for v in attachments.values()) if attachments else ([host.get("NetworkMode","bridge")] if info.get("_restore_network_id") else sorted(networks)),
        "IPv4":info.get("_restore_ipv4") or ("Automatic" if info.get("_restore_network_id") else {k:((v.get("IPAMConfig") or {}).get("IPv4Address") or v.get("IPAddress") or "Automatic") for k,v in networks.items()}),
        "Service ports":restore_service_ports(info),
        "Ports":host.get("PortBindings") or {},
        "Runtime dependencies":restore_dependency_view(info),
        "Mounts":sorted([{"source":m.get("Source"),"target":m.get("Destination"),"type":m.get("Type"),"mode":(backup_runtime_dependency(m) or {}).get("restore_mode") if planned and backup_runtime_dependency(m) else m.get("Mode") or ("rw" if m.get("RW",True) else "ro")} for m in info.get("Mounts",[])],key=lambda m:str(m["target"])),
        "Environment":sorted(config.get("Env") or []),
        "Privileged":bool(host.get("Privileged")),
        "Restart policy":host.get("RestartPolicy") or {"Name":"no"},
        "CPU shares":host.get("CpuShares",0),
        "CPU limit (nano CPUs)":host.get("NanoCpus",0),
        "Memory limit (bytes)":host.get("Memory",0),
        "Entrypoint":config.get("Entrypoint"),
        "Command":config.get("Cmd"),
        "User":config.get("User"),
        "Working directory":config.get("WorkingDir"),
        "Capabilities added":host.get("CapAdd") or [],
        "Capabilities dropped":host.get("CapDrop") or [],
        "Security options":host.get("SecurityOpt") or [],
    }


def restore_comparison_member(manifest,folder,info,items,group=False):
    archived=json.loads(safe_backup_child(folder,"container.json").read_text())
    name=info.get("_restore_target_name",manifest["container_name"])
    found=find_container_by_name(name)
    current=DockerClient().inspect_container(found["Id"]) if found else None
    proposed=restore_configuration_view(info,name,info.get("_restore_repository"),planned=True)
    if info.get("_restore_recreate"):
        if not info.get("_restore_ipv4"):
            proposed["IPv4"]="Automatic (assigned at startup)"
        if group or info.get("_restore_cross_server") or info.get("_restore_alternate") or info.get("_restore_replace_id") or info.get("_restore_network_id"):
            proposed["Restart policy"]={"Name":"no","MaximumRetryCount":0}
    elif info.get("_restore_cross_server"):
        proposed["Restart policy"]={"Name":"no","MaximumRetryCount":0}
    if group and manifest.get("network_provider"):
        proposed["Network mode"]="container: recovered provider "+manifest["network_provider"]
    return {"template_socket":archived_socket_option(archived,manifest,folder),"network_driver":info.get("_restore_network_driver",""),"editable":bool(info.get("_restore_recreate") and not group),"backup_id":manifest["backup_id"],"origin":manifest["server_name"],"name":name,
            "original":restore_configuration_view(archived,repository=backup_restore_repository(manifest,folder)),
            "current":restore_configuration_view(current) if current else None,
            "current_id":current.get("Id") if current else None,"proposed":proposed,
            "storage":[{"path":x["source"],"exists":x["existed"]} for x in items],
            "notes":["Environment values are visible. Review in a private browser session.","Repository reference is for management; actual image must match the archived ID."]}


def restore_comparison(version,folder,info,items):
    return [restore_comparison_member(verify_backup_folder(folder),folder,info,items)]


def group_restore_comparison(members):
    return [restore_comparison_member(m,folder,info,items,group=True) for m,folder,info,items in members]


def restore_comparison_digest(comparison):
    return hashlib.sha256(json.dumps(comparison,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()


def require_restore_comparison(payload,comparison):
    if payload.get("comparison_digest")!=restore_comparison_digest(comparison):
        raise AppError("Restore configuration changed or was not reviewed; reopen the restore wizard",409)


def start_restore(payload,remote_context=None):
    with MIGRATION_START_LOCK:
        if active_source_job() or active_destination_transaction():
            raise AppError("Another operation is active or requires recovery",409)
        if payload.get("confirmed") is not True:
            raise AppError("Restore requires explicit confirmation",400)
        destination=confirm_backup_restore_destination(payload)
        version,folder,info,items=restore_plan(payload)
        require_restore_comparison(payload,restore_comparison(version,folder,info,items))
        require_restore_storage_approval(payload,info,items)
        if info.get("_restore_alternate") and payload.get("alternate_confirmed") is not True:
            raise AppError("Confirm alternate recovery",409)
        if info.get("_restore_cross_server") and payload.get("cross_server_confirmed") is not True:
            raise AppError("Cross-server recovery requires explicit approval",409)
        job={**destination,"backup_origin_server_name":version["server_name"],"id":str(uuid.uuid4()),"type":"restore","created_at":utc_now(),"status":"queued","phase":"queued","runtime":[],"restore_entries":[],"container_name":version["container_name"],"archive_path":version["path"]}
        if remote_context:
            job.update(remote_context)
        backup_save(job)
        threading.Thread(target=restore_worker,args=(job,copy.deepcopy(payload)),daemon=True).start()
        return job


def recover_backups():
    for job in backup_records():
        if job.get("status") in {"queued","running","recovery_required"}:
            if job.get("remote_previous_status") and not job.get("runtime"):
                job.update(status=job.pop("remote_previous_status"),phase="interrupted",remote_status="unconfirmed")
                update_remote_retry_deadline(job)
                backup_save(job)
                continue
            if job.get("type") == "restore":
                # Never auto-start a potentially half-restored workload on restart.
                job.update(status="recovery_required",phase="interrupted",error="Interrupted restore: preserve original directories and recover manually")
                backup_save(job)
                continue
            errors = backup_recover_runtime(job)
            job.update(status="recovery_required" if errors else "completed_with_errors" if job.get("versions") else "failed",phase="interrupted",recovery_errors=errors)
            if not errors:
                job["runtime"] = []
                job.pop("error",None)
                job["detail"]="Runtime recovered; previous backup records preserved"
                if job.get("recovery_warnings"):
                    job["detail"] += "; runtime health warnings: "+"; ".join(job["recovery_warnings"])
            backup_save(job)


# ---------- HTTP handler ----------


class Handler(BaseHTTPRequestHandler):
    server_version = f"UnraidMigrator/{APP_VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, max_bytes: int = 2 * 1024 * 1024) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise AppError("Invalid Content-Length", 400) from exc
        if length < 0 or length > max_bytes:
            raise AppError("Request body is too large", 413)
        return self.rfile.read(length) if length else b""

    def _read_json(self, max_bytes: int = 2 * 1024 * 1024) -> tuple[bytes, dict[str, Any]]:
        body = self._read_body(max_bytes)
        if not body:
            return body, {}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AppError("Invalid JSON body", 400) from exc
        if not isinstance(payload, dict):
            raise AppError("JSON body must be an object", 400)
        return body, payload

    def _session(self) -> dict[str, Any] | None:
        return verify_session(cookie_value(self.headers.get("Cookie"), "um_session"))

    def _require_session(self, csrf: bool = False) -> dict[str, Any]:
        session = self._session()
        if not session:
            raise AppError("Authentication required", 401)
        if csrf and not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), str(session.get("csrf", ""))):
            raise AppError("Invalid CSRF token", 403)
        return session

    def _serve_static(self, path: str) -> None:
        relative = "index.html" if path == "/" else path.lstrip("/")
        if ".." in Path(relative).parts:
            raise AppError("Invalid path", 400)
        file_path = (WEB_DIR / relative).resolve()
        if WEB_DIR.resolve() not in file_path.parents or not file_path.is_file():
            raise AppError("Not found", 404)
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; img-src 'self' data:",
        )
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/healthz":
                self._json(200, {"ok": True, "version": APP_VERSION})
                return
            if path in {"/", "/app.js", "/style.css", "/icons/icon-source.svg", "/icons/icon-64.png"}:
                self._serve_static(path)
                return
            if path.startswith("/peer/"):
                body = b""
                peer = verify_peer_request(self, body, path)
                if path == "/peer/status":
                    self._json(200, local_status())
                elif path == "/peer/containers":
                    items = [container_summary(item) for item in DockerClient().containers() if not is_self_container(item.get("Id", ""))]
                    items.sort(key=lambda item: item["name"].lower())
                    self._json(200, {"containers": items})
                elif path == "/peer/images":
                    self._json(200, {"images": image_summaries()})
                elif path.startswith("/peer/container/") and path.endswith("/analysis"):
                    container_id = path.split("/")[3]
                    self._json(200, analyze_container(container_id))
                elif path.startswith("/peer/jobs/"):
                    job_id = path.rsplit("/", 1)[-1]
                    self._json(200, load_job(job_id))
                else:
                    raise AppError("Peer endpoint not found", 404)
                return

            session = self._require_session()
            if path == "/api/session":
                self._json(200, {"authenticated": True, "username": APP_USERNAME, "csrf": session["csrf"], "version": APP_VERSION})
            elif path == "/api/status":
                self._json(200, local_status())
            elif path == "/api/servers":
                self._json(200, {"servers": list_servers()})
            elif path == "/api/containers":
                query = urllib.parse.parse_qs(parsed.query)
                server_id = (query.get("server_id") or [load_state()["server_id"]])[0]
                self._json(200, get_server_containers(server_id))
            elif path == "/api/analysis":
                query = urllib.parse.parse_qs(parsed.query)
                server_id = (query.get("server_id") or [""])[0]
                container_id = (query.get("container_id") or [""])[0]
                self._json(200, get_server_analysis(server_id, container_id))
            elif path == "/api/images":
                query = urllib.parse.parse_qs(parsed.query)
                server_id = (query.get("server_id") or [load_state()["server_id"]])[0]
                self._json(200, get_server_images(server_id))
            elif path == "/api/backups/schedules":
                self._json(200,{"schedules":load_schedules()})
            elif path == "/api/backups/catalog":
                query=urllib.parse.parse_qs(parsed.query)
                root=(query.get("root") or ["/mnt/user/backups/docker"])[0]
                self._json(200,{"storage_server":public_server_info(),"versions":backup_catalog(root),"failed_versions":failed_backup_catalog(root)})
            elif path == "/api/backups":
                self._json(200, {"jobs": [j for j in backup_records() if not j.get("history_hidden")]})
            elif path == "/api/jobs":
                self._json(200, {"jobs": list_jobs()})
            elif path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) != 4:
                    raise AppError("Invalid job reference", 400)
                _, _, source_server_id, job_id = parts
                self._json(200, get_job_from_server(source_server_id, job_id))
            elif path == "/api/settings":
                state = load_state()
                self._json(200, {"settings": public_server_info(state), "peers": [{key: value for key, value in peer.items() if key != "secret"} for peer in state.get("peers", {}).values()]})
            else:
                self._serve_static(path)
        except AppError as exc:
            self._json(exc.status, {"error": str(exc)})
        except Exception as exc:
            LOG.exception("GET failed")
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/login":
                _, payload = self._read_json()
                if not APP_PASSWORD:
                    raise AppError("APP_PASSWORD is not configured", 503)
                client_key = self.client_address[0]
                now = time.time()
                with LOGIN_LOCK:
                    record = LOGIN_FAILURES.get(client_key, {"count": 0, "locked_until": 0})
                    if record.get("locked_until", 0) > now:
                        raise AppError("Too many login attempts. Try again later.", 429)
                valid_login = hmac.compare_digest(str(payload.get("username", "")), APP_USERNAME) and hmac.compare_digest(
                    str(payload.get("password", "")), APP_PASSWORD
                )
                if not valid_login:
                    with LOGIN_LOCK:
                        record = LOGIN_FAILURES.get(client_key, {"count": 0, "locked_until": 0})
                        record["count"] = int(record.get("count", 0)) + 1
                        if record["count"] >= 8:
                            record["locked_until"] = now + 300
                            record["count"] = 0
                        LOGIN_FAILURES[client_key] = record
                    raise AppError("Invalid username or password", 401)
                with LOGIN_LOCK:
                    LOGIN_FAILURES.pop(client_key, None)
                token, csrf = create_session()
                cookie = f"um_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_HOURS * 3600}"
                self._json(200, {"ok": True, "csrf": csrf}, {"Set-Cookie": cookie})
                return
            if path == "/peer/pair":
                _, payload = self._read_json()
                if not load_state().get("lan_ip"):
                    raise PeerError("Configure this server's LAN IP in Settings before pairing", 409)
                consume_pair_code(str(payload.get("code") or ""))
                remote = payload.get("server") or {}
                remote_id = str(remote.get("server_id") or "")
                if not remote_id:
                    raise PeerError("Pairing request did not include a server ID", 400)
                remote_lan_ip = validate_ipv4(str(remote.get("lan_ip") or ""), field="Remote server LAN IP")
                shared_secret = secrets.token_urlsafe(48)
                remote_url = normalize_peer_url(str(payload.get("url") or ""))
                state = load_state()
                if remote_id == state["server_id"]:
                    raise PeerError("A server cannot be paired with itself", 409)
                state["peers"][remote_id] = {
                    **remote,
                    "url": remote_url,
                    "secret": shared_secret,
                    "paired_at": utc_now(),
                    "lan_ip": remote_lan_ip,
                }
                save_state(state)
                self._json(200, {"server": public_server_info(state), "secret": shared_secret})
                return
            if path == "/peer/image/load":
                raise AppError("Legacy image upload is disabled; upgrade both agents", 410)
            if path.startswith("/peer/"):
                body, payload = self._read_json(max_bytes=8 * 1024 * 1024)
                peer = verify_peer_request(self, body, path)
                with MIGRATION_START_LOCK:
                    self._handle_peer_post(path, payload, peer)
                return

            self._require_session(csrf=True)
            _, payload = self._read_json(max_bytes=8 * 1024 * 1024)
            if path == "/api/logout":
                self._json(200, {"ok": True}, {"Set-Cookie": "um_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
            elif path == "/api/pair-code":
                self._json(200, generate_pair_code())
            elif path == "/api/peers":
                if not load_state().get("lan_ip"):
                    raise AppError("Configure this server's LAN IP in Settings before pairing", 409)
                peer_url = normalize_peer_url(str(payload.get("url") or ""))
                code = str(payload.get("code") or "")
                local = public_server_info()
                response = http_json(peer_url + "/peer/pair", "POST", {"code": code, "server": local, "url": advertised_url()})
                remote = response["server"]
                remote_lan_ip = validate_ipv4(str(remote.get("lan_ip") or ""), field="Remote server LAN IP")
                state = load_state()
                if remote.get("server_id") == state["server_id"]:
                    raise AppError("A server cannot be paired with itself", 409)
                state["peers"][remote["server_id"]] = {
                    **remote,
                    "url": peer_url,
                    "secret": response["secret"],
                    "paired_at": utc_now(),
                    "lan_ip": remote_lan_ip,
                }
                save_state(state)
                self._json(200, {"peer": {key: value for key, value in state["peers"][remote["server_id"]].items() if key != "secret"}})
            elif path == "/api/jobs/delete-history":
                self._json(200, delete_history_jobs(payload.get("category"), payload.get("job_ids")))
            elif path == "/api/jobs/clear-logs":
                raise AppError("Use the new status-specific history deletion controls", 409)
            elif path == "/api/backups/schedules":
                self._json(200,{"schedules":schedule_action(payload)})
            elif path == "/api/backups/failed/delete":
                self._json(200,delete_failed_backup(payload))
            elif path == "/api/backups/catalog/action":
                self._json(200,backup_catalog_action(payload))
            elif path == "/api/restores/remote-start":
                self._json(202,remote_restore_plan_request(payload,execute=True))
            elif path == "/api/restores/remote-status":
                self._json(200,proxy_remote_restore_status(payload))
            elif path == "/api/restores/remote-plan-preview":
                self._json(200,remote_restore_plan_request(payload))
            elif path == "/api/restores/remote-copy":
                self._json(200,start_existing_copy(payload))
            elif path == "/api/restores/remote-discovery":
                self._json(200,check_remote_restore_destination(payload))
            elif path == "/api/restores/options":
                self._json(200,restore_options_response(payload))
            elif path == "/api/restores/group-plan":
                self._json(200,restore_group_plan_response(payload))
            elif path == "/api/restores/group-start":
                self._json(202,start_group_restore(payload))
            elif path == "/api/restores/plan":
                self._json(200,restore_plan_response(payload))
            elif path == "/api/restores/start":
                self._json(202,start_restore(payload))
            elif path == "/api/backups/plan":
                root,plans=backup_plan(payload)
                self._json(200,{"start_order":[p["name"] for p in plans],"stop_order":[p["name"] for p in reversed(plans)],"dependencies":[{"container":p["name"],"provider":next(q["name"] for q in plans if q["id"]==p["network_provider"])} for p in plans if p["network_provider"]]})
            elif path == "/api/backups/purge":
                self._json(200,purge_local_backups(payload))
            elif path == "/api/backups/clear-operations":
                self._json(200,clear_backup_operation_logs())
            elif path == "/api/backups/start":
                self._json(202, start_backup(payload))
            elif path == "/api/image/check":
                self._json(200, check_images_on_servers(payload))
            elif path == "/api/preflight":
                destination_id = str(payload.get("destination_server_id") or "")
                local_id = load_state()["server_id"]
                if destination_id == local_id:
                    self._json(200, destination_preflight(payload))
                else:
                    self._json(200, signed_peer_json(destination_id, "/peer/preflight", "POST", payload))
            elif path == "/api/migrations":
                source_id = str(payload.get("source_server_id") or "")
                local_id = load_state()["server_id"]
                if source_id == local_id:
                    job = start_local_migration(payload)
                else:
                    job = signed_peer_json(source_id, "/peer/migrations/start", "POST", payload)
                self._json(202, {"source_server_id": source_id, "job": job})
            elif path.startswith("/api/jobs/") and path.endswith("/rollback"):
                parts = path.strip("/").split("/")
                source_server_id, job_id = parts[2], parts[3]
                if source_server_id == load_state()["server_id"]:
                    result = rollback_job(job_id)
                else:
                    result = signed_peer_json(source_server_id, f"/peer/jobs/{job_id}/rollback", "POST", {})
                self._json(200, result)
            elif path == "/api/settings":
                state = load_state()
                if "server_name" in payload:
                    state["server_name"] = str(payload["server_name"]).strip()[:80] or state["server_name"]
                if "lan_ip" in payload:
                    state["lan_ip"] = validate_ipv4(str(payload["lan_ip"]), field="LAN IP")
                if "web_port" in payload:
                    state["web_port"] = validate_port(payload["web_port"], field="Web port")
                if "rsync_port" in payload:
                    state["rsync_port"] = validate_port(payload["rsync_port"], field="Transfer port")
                if int(state["web_port"]) == int(state["rsync_port"]):
                    raise AppError("Web and transfer ports must be different", 400)
                save_state(state)
                self._json(200, {"settings": public_server_info(state), "restart_required": state["web_port"] != WEB_PORT or state["rsync_port"] != RSYNC_PORT})
            elif path.startswith("/api/peers/") and path.endswith("/delete"):
                peer_id = path.split("/")[3]
                state = load_state()
                state.get("peers", {}).pop(peer_id, None)
                save_state(state)
                self._json(200, {"ok": True})
            else:
                raise AppError("Not found", 404)
        except AppError as exc:
            self._json(exc.status, {"error": str(exc)})
        except Exception as exc:
            LOG.exception("POST failed")
            self._json(500, {"error": str(exc)})

    def _handle_peer_post(self, path: str, payload: dict[str, Any], peer: dict[str, Any]) -> None:
        job_id = str(payload.get("job_id") or "")
        peer_id = self.headers.get("X-Migrator-Peer", "")
        if path == "/peer/restore/start":
            self._json(202,remote_restore_start(payload,peer_id))
            return
        if path == "/peer/restore/status":
            self._json(200,remote_restore_status(payload,peer_id))
            return
        if path == "/peer/restore/plan-preview":
            self._json(200,remote_restore_plan_preview(payload))
            return
        if path == "/peer/restore/discovery":
            self._json(200,remote_restore_discovery(payload))
            return
        if path in {"/peer/backup/preflight","/peer/backup/reserve","/peer/backup/commit","/peer/backup/abort"}:
            with MIGRATION_START_LOCK:
                self._json(200,remote_backup_endpoint(path,payload,peer_id,peer))
            return
        if path == "/peer/job/reserve":
            reserve_destination(job_id, peer_id)
            self._json(200, {"ok": True})
            return
        guarded = {"/peer/storage/prepare", "/peer/rsync/start", "/peer/rsync/stop",
                   "/peer/image/transfer/start", "/peer/image/transfer/load",
                   "/peer/image/ensure", "/peer/image/status", "/peer/container/create",
                   "/peer/container/validate", "/peer/template/save", "/peer/job/commit",
                   "/peer/job/cleanup", "/peer/container/action", "/peer/image/cleanup"}
        tx = None
        if path in guarded:
            tx = read_transaction(job_id)
            if tx is None:
                if path == "/peer/job/cleanup":
                    # Tombstone prevents a delayed reserve from opening this job again.
                    write_transaction({"job_id": job_id, "peer_id": peer_id, "status": "aborted",
                                       "storage": [], "container": None, "template": None})
                    self._json(200, {"ok": True, "removed_containers": []})
                    return
                raise AppError("Destination transaction is not reserved", 409)
            if tx["peer_id"] != peer_id:
                raise AppError("Destination transaction belongs to another peer", 403)
            if tx["status"] in {"committed", "aborted", "rolled_back"}:
                if (path == "/peer/job/commit" and tx["status"] == "committed") or (path == "/peer/job/cleanup" and tx["status"] == "aborted"):
                    self._json(200, {"ok": True})
                    return
                if not ((path == "/peer/container/action" and tx["status"] in {"committed", "rolled_back"})
                        or (path == "/peer/image/cleanup" and tx["status"] == "aborted")):
                    raise AppError("Destination transaction is already closed", 409)
            if tx["status"] in {"aborting", "backing_up"} and path != "/peer/job/cleanup":
                raise AppError("Destination transaction must be recovered before further operations", 409)
        if path == "/peer/job/commit":
            if tx["status"] != "prepared" or not tx.get("destination_container_id") or tx.get("file_receiver") or ACTIVE_RSYNC:
                raise AppError("Destination transaction is not prepared", 409)
            inspect = DockerClient().inspect_container(tx["destination_container_id"])
            state = inspect.get("State") or {}
            if not state.get("Running") or (state.get("Health") or {}).get("Status") in {"unhealthy", "starting"} or int(inspect.get("RestartCount") or 0) > 0:
                raise AppError("Destination is no longer ready; refusing commit", 409)
            tx["status"] = "committed"
            write_transaction(tx)
            self._json(200, {"ok": True})
        elif path == "/peer/image/source-check":
            self._json(200, source_image_status(payload))
        elif path == "/peer/image/check":
            self._json(200, image_availability(payload))
        elif path == "/peer/preflight":
            self._json(200, destination_preflight(payload))
        elif path == "/peer/storage/prepare":
            preflight = destination_preflight(payload)
            if not preflight["ok"]:
                raise AppError("Destination preflight changed: " + "; ".join(i["message"] for i in preflight["issues"]), 409)
            backup_destination(tx, payload)
            ensure_destination_network(payload)
            mounts = prepare_destination_storage(payload, transactional=True)
            tx["prepared_mounts"] = mounts
            write_transaction(tx)
            self._json(200, {"mounts": mounts, "removed_container_id": ""})
        elif path == "/peer/rsync/start":
            if tx["status"] != "prepared" or not any(
                m.get("transfer_data", True) and m["destination_path"] == payload.get("destination_path")
                and bool(m.get("is_file")) == bool(payload.get("is_file"))
                for m in tx.get("prepared_mounts", [])
            ):
                raise AppError("Rsync target was not prepared for this migration", 409)
            source_ip = peer.get("lan_ip") or self.client_address[0]
            destination = str(payload["destination_path"])
            if payload.get("is_file"):
                # Do not expose the target file's parent and unrelated siblings over rsync.
                local = host_to_local(destination)
                if tx.get("file_receiver") or ACTIVE_RSYNC:
                    raise AppError("Previous file receiver has not been closed", 409)
                staging = transaction_path(job_id).parent / "file-staging" / uuid.uuid4().hex / local.name
                tx["file_receiver"] = {"destination": destination, "staging": str(staging)}
                write_transaction(tx)
                result = start_rsync_daemon_for_local_path(job_id, staging, source_ip, is_file=True)
            else:
                result = start_rsync_daemon(job_id, destination, source_ip, False)
            self._json(200, result)
        elif path == "/peer/rsync/stop":
            stop_rsync_daemon(job_id)
            receiver = tx.get("file_receiver")
            if receiver:
                staging = Path(receiver["staging"])
                if payload.get("complete"):
                    if not staging.is_file() or staging.is_symlink():
                        raise AppError("Transferred file is missing or unsafe", 409)
                    target = host_to_local(receiver["destination"])
                    if target.exists() and not target.is_file():
                        raise AppError("Destination file path is no longer a regular file", 409)
                    copy_snapshot(staging, target)
                shutil.rmtree(staging.parent, ignore_errors=True)
                tx["file_receiver"] = None
                write_transaction(tx)
            self._json(200, {"ok": True})
        elif path == "/peer/image/transfer/start":
            source_ip = peer.get("lan_ip") or self.client_address[0]
            result = prepare_image_transfer_receiver(
                str(payload.get("job_id") or ""),
                source_ip,
            )
            self._json(200, result)
        elif path == "/peer/image/transfer/load":
            result = load_transferred_image(
                str(payload.get("job_id") or ""),
                str(payload.get("image") or ""),
                str(payload.get("sha256") or ""),
                int(payload.get("size") or 0),
            )
            self._json(200, result)
        elif path == "/peer/image/ensure":
            image = str(payload.get("image") or "")
            mode = str(payload.get("mode") or "pull_source")
            self._json(200, start_image_ensure_task(image, mode))
        elif path == "/peer/image/status":
            self._json(200, _image_task_snapshot(str(payload.get("task_id") or "")))
        elif path == "/peer/image/cleanup":
            if tx["status"] != "aborted" or active_destination_transaction() or active_source_job():
                raise AppError("Image cleanup is unsafe while another migration is active", 409)
            image = str(payload.get("image") or "")
            image_id = str(payload.get("image_id") or "")
            if not image_id:
                raise AppError("Image ID is required for safe cleanup", 400)
            self._json(200, DockerClient().remove_image_if_unused(image, image_id))
        elif path == "/peer/container/create":
            job_id = str(payload.get("job_id") or "").strip()
            if not job_id:
                raise AppError("Migration job ID is required", 400)
            if tx["status"] != "prepared":
                raise AppError("Destination transaction is not prepared", 409)
            plan = payload["plan"]
            if plan.get("destination_name") != tx.get("destination_name"):
                raise AppError("Container name differs from the reserved destination", 409)
            source_inspect = payload["source_inspect"]
            prepared_mounts = tx.get("prepared_mounts") or []
            for mapping in prepared_mounts:
                if mapping.get("type")=="bind" and not runtime_socket(mapping):
                    local=host_to_local(str(mapping["destination_path"]))
                    assert_no_nested_mounts(local)
                    if not (local.is_dir() or local.is_file()) or local.is_file()!=bool(mapping.get("is_file")):
                        raise AppError("Transferred bind path missing or wrong type: "+str(mapping["destination_path"]),409)
            ensure_destination_network(plan)
            create_payload = build_container_payload(source_inspect, plan, prepared_mounts)
            labels = create_payload.setdefault("Labels", {})
            labels["com.unraid.migrator.managed"] = "true"
            labels["com.unraid.migrator.job_id"] = job_id
            labels["com.unraid.migrator.source_server_id"] = str(plan.get("source_server_id") or "")

            client = DockerClient()
            name_conflict = find_container_by_name(str(plan.get("destination_name") or ""))
            if name_conflict and str((name_conflict.get("Labels") or {}).get("com.unraid.migrator.job_id") or "") != job_id:
                raise AppError("Destination name was claimed after preparation", 409)

            existing = client.containers_with_label("com.unraid.migrator.job_id", job_id)
            if existing:
                container_id = str(existing[0].get("Id") or "")
                inspect = client.inspect_container(container_id)
                if not bool((inspect.get("State") or {}).get("Running")):
                    try:
                        client.start_container(container_id)
                    except Exception as exc:
                        try:
                            client.remove_container(container_id)
                        except Exception:
                            pass
                        raise AppError(f"Destination container start failed: {exc}", getattr(exc, "status", 500)) from exc
                tx["destination_container_id"] = container_id
                write_transaction(tx)
                self._json(200, {"container_id": container_id, "reused": True})
                return

            container_id = client.create_container(plan["destination_name"], create_payload)
            tx["destination_container_id"] = container_id
            write_transaction(tx)
            try:
                client.start_container(container_id)
            except Exception as exc:
                # Container creation and start are one migration transaction. If
                # start fails, remove the stopped definition immediately so the
                # image can also be cleaned safely.
                cleanup_error = ""
                try:
                    client.remove_container(container_id)
                except Exception as remove_exc:
                    cleanup_error = f"; cleanup also failed: {remove_exc}"
                raise AppError(
                    f"Destination container was created but could not start: {exc}{cleanup_error}",
                    getattr(exc, "status", 500),
                ) from exc
            self._json(200, {"container_id": container_id})
        elif path == "/peer/job/cleanup":
            job_id = str(payload.get("job_id") or "").strip()
            if not job_id:
                raise AppError("Migration job ID is required", 400)
            tx["restore_storage"] = bool(tx.get("restore_storage") or tx["status"] == "prepared")
            tx["status"] = "aborting"
            write_transaction(tx)
            stop_rsync_daemon(job_id)
            client = DockerClient()
            removed: list[str] = []
            errors: list[str] = []
            for item in client.containers_with_label("com.unraid.migrator.job_id", job_id):
                container_id = str(item.get("Id") or "")
                try:
                    inspect = client.inspect_container(container_id)
                    client.set_restart_policy(container_id, {"Name": "no", "MaximumRetryCount": 0})
                    if bool((inspect.get("State") or {}).get("Running")):
                        client.stop_container(container_id)
                    client.remove_container(container_id)
                    removed.append(container_id)
                except Exception as exc:
                    errors.append(f"{container_id[:12]}: {exc}")
            stop_rsync_daemon(job_id)
            if not errors:
                try:
                    restore_destination(tx)
                except Exception as exc:
                    errors.append(f"Destination restoration failed: {exc}")
            incoming = incoming_image_path(job_id)
            shutil.rmtree(incoming.parent, ignore_errors=True)
            shutil.rmtree(transaction_path(job_id).parent / "file-staging", ignore_errors=True)
            self._json(200, {"ok": not errors, "removed_containers": removed, "errors": errors})
        elif path == "/peer/container/validate":
            if tx["status"] != "prepared" or payload.get("container_id") != tx.get("destination_container_id"):
                raise AppError("Container does not belong to the transaction", 409)
            inspect = DockerClient().inspect_container(str(payload.get("container_id") or ""))
            state = inspect.get("State") or {}
            self._json(
                200,
                {
                    "running": bool(state.get("Running")),
                    "status": state.get("Status"),
                    "health": (state.get("Health") or {}).get("Status"),
                    "restart_count": inspect.get("RestartCount", 0),
                },
            )
        elif path == "/peer/container/action":
            container_id = str(payload.get("container_id") or "")
            action = str(payload.get("action") or "")
            if tx["status"] not in {"committed", "rolled_back"} or tx.get("destination_container_id") != container_id or action != "stop":
                raise AppError("Container action does not belong to a committed migration", 409)
            if active_destination_transaction() or active_source_job():
                raise AppError("Server has another active migration", 409)
            if action == "stop":
                client = DockerClient()
                client.set_restart_policy(container_id, {"Name": "no", "MaximumRetryCount": 0})
                client.stop_container(container_id)
                if (client.inspect_container(container_id).get("State") or {}).get("Running"):
                    raise AppError("Destination is still running", 409)
                tx["status"] = "rolled_back"
                write_transaction(tx)
            elif action == "start":
                DockerClient().start_container(container_id)
            else:
                raise AppError("Unsupported peer container action", 400)
            self._json(200, {"ok": True})
        elif path == "/peer/template/save":
            if tx["status"] != "prepared" or payload.get("container_name") != tx.get("destination_name"):
                raise AppError("Template does not belong to the transaction", 409)
            filename = save_unraid_template(str(payload["container_name"]), str(payload["xml"]))
            self._json(200, {"filename": filename})
        elif path == "/peer/migrations/start":
            self._json(202, start_local_migration(payload))
        elif path.startswith("/peer/jobs/") and path.endswith("/rollback"):
            job_id = path.split("/")[3]
            self._json(200, rollback_job(job_id))
        else:
            raise AppError("Peer endpoint not found", 404)

    def _handle_peer_image_load(self, path: str) -> None:
        peer_id = self.headers.get("X-Migrator-Peer", "")
        peer = get_peer(peer_id)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise AppError("Invalid image Content-Length", 400) from exc
        if length <= 0:
            raise AppError("Image archive is empty", 400)
        timestamp = self.headers.get("X-Migrator-Timestamp", "")
        nonce = self.headers.get("X-Migrator-Nonce", "")
        expected_hash = self.headers.get("X-Migrator-Content-SHA256", "")
        signature = self.headers.get("X-Migrator-Signature", "")
        try:
            timestamp_int = int(timestamp)
        except ValueError as exc:
            raise PeerError("Invalid peer timestamp", 401) from exc
        if abs(int(time.time()) - timestamp_int) > 300:
            raise PeerError("Peer request expired", 401)
        expected_signature = peer_signature(peer["secret"], "POST", path, timestamp, nonce, expected_hash)
        if not hmac.compare_digest(expected_signature, signature):
            raise PeerError("Invalid peer signature", 401)
        replay_key = f"{peer_id}:{nonce}"
        now = time.time()
        with NONCE_LOCK:
            for key, expiry in list(RECENT_NONCES.items()):
                if expiry < now:
                    RECENT_NONCES.pop(key, None)
            if replay_key in RECENT_NONCES:
                raise PeerError("Replayed peer request", 401)
            RECENT_NONCES[replay_key] = now + 600
        temp = TMP_DIR / f"image-load-{uuid.uuid4().hex}.tar"
        temp.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        remaining = length
        with temp.open("wb") as handle:
            while remaining:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise AppError("Image upload ended early", 400)
                handle.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
        if not hmac.compare_digest(digest.hexdigest(), expected_hash):
            temp.unlink(missing_ok=True)
            raise PeerError("Image archive hash mismatch", 401)
        image = str(self.headers.get("X-Migrator-Image") or "").strip()
        if not image:
            temp.unlink(missing_ok=True)
            raise AppError("Image name header is required", 400)
        client = DockerClient()
        before = client.inspect_image(image)
        try:
            client.load_image(temp)
            after = client.inspect_image(image)
            if not after:
                raise DockerError(f"Image load ended but {image} is not present", 502)
            self._json(
                200,
                {
                    "ok": True,
                    "image_id": str(after.get("Id") or ""),
                    "created_by_job": before is None,
                },
            )
        finally:
            temp.unlink(missing_ok=True)


def advertised_url() -> str:
    state = load_state()
    ip = state.get("lan_ip") or "127.0.0.1"
    return f"http://{ip}:{state.get('web_port', WEB_PORT)}"


def local_status() -> dict[str, Any]:
    state = load_state()
    docker = DockerClient().version()
    containers = DockerClient().containers()
    return {
        "ok": True,
        "app": APP_NAME,
        "version": APP_VERSION,
        "migration_protocol_version": MIGRATION_PROTOCOL_VERSION,
        "server": public_server_info(state),
        "docker_version": docker.get("Version"),
        "docker_api_version": docker.get("ApiVersion"),
        "container_count": len(containers),
        "host_network_required": True,
        "configured": bool(state.get("lan_ip")),
        "self_container_id": SELF_CONTAINER_ID,
    }


def list_servers() -> list[dict[str, Any]]:
    state = load_state()
    servers = [{**public_server_info(state), "local": True, "connected": True, "url": advertised_url()}]
    for peer_id, peer in state.get("peers", {}).items():
        item = {key: value for key, value in peer.items() if key != "secret"}
        item["local"] = False
        item["connected"] = False
        try:
            status = signed_peer_json(peer_id, "/peer/status", "GET", None, timeout=5)
            item.update(status.get("server") or {})
            item["docker_version"] = status.get("docker_version")
            item["container_count"] = status.get("container_count")
            item["connected"] = True
        except AppError as exc:
            item["error"] = str(exc)
        servers.append(item)
    return servers


def get_server_containers(server_id: str) -> dict[str, Any]:
    local_id = load_state()["server_id"]
    if server_id == local_id:
        items = [container_summary(item) for item in DockerClient().containers() if not is_self_container(item.get("Id", ""))]
        items.sort(key=lambda item: item["name"].lower())
        return {"containers": items}
    return signed_peer_json(server_id, "/peer/containers", "GET")


def get_server_analysis(server_id: str, container_id: str) -> dict[str, Any]:
    if server_id == load_state()["server_id"]:
        return analyze_container(container_id)
    return signed_peer_json(server_id, f"/peer/container/{urllib.parse.quote(container_id, safe='')}/analysis", "GET")


def get_server_images(server_id: str) -> dict[str, Any]:
    if server_id == load_state()["server_id"]:
        return {"images": image_summaries()}
    return signed_peer_json(server_id, "/peer/images", "GET")


def get_job_from_server(source_server_id: str, job_id: str) -> dict[str, Any]:
    if source_server_id == load_state()["server_id"]:
        return load_job(job_id)
    return signed_peer_json(source_server_id, f"/peer/jobs/{urllib.parse.quote(job_id, safe='')}", "GET")


def recover_interrupted_jobs() -> None:
    for job in list_jobs():
        if job.get("status") not in {"queued", "running"}:
            continue
        job_id = job["id"]
        plan = {**(job.get("plan") or {}), "_job_id": job_id}
        confirmed = False
        if not job.get("commit_attempted") and plan.get("destination_server_id"):
            try:
                result = destination_call(plan, "/peer/job/cleanup", {"job_id": job_id}, timeout=TRANSFER_TIMEOUT)
                confirmed = bool(result.get("ok"))
            except Exception as exc:
                job_log(job_id, f"Destination cleanup unconfirmed: {exc}")
        if confirmed and job.get("source_stop_intent"):
            try:
                if plan.get("restart_source_on_failure", True):
                    client = DockerClient()
                    client.set_restart_policy(plan["container_id"], job.get("source_restart_policy") or {"Name": "no"})
                    if job.get("source_was_running"):
                        client.start_container(plan["container_id"])
            except Exception as exc:
                confirmed = False
                job_log(job_id, f"Source recovery failed: {exc}")
        status = "failed" if confirmed else "recovery_required"
        message = "Agent restarted during migration; destination cleanup confirmed" if confirmed else "Agent restarted during migration; manual recovery required"
        update_job(job_id, status=status, phase=status, error=message, completed_at=utc_now())
        job_log(job_id, message)


def initialize() -> None:
    for path in (DATA_DIR, JOBS_DIR, TMP_DIR, RSYNC_DIR):
        path.mkdir(parents=True, exist_ok=True)
    load_state()
    session_secret()
    stop_rsync_daemon()
    recover_interrupted_jobs()
    recover_backups()
    for path in (DATA_DIR / "remote-backups").glob("*.json"):
        tx=json.loads(path.read_text())
        if tx.get("status")=="receiving":
            tx["status"]="aborted"
            atomic_write_json(path,tx)


def main() -> None:
    initialize()
    threading.Thread(target=schedule_loop,daemon=True,name="backup-scheduler").start()
    if not APP_PASSWORD:
        LOG.warning("APP_PASSWORD is empty; web login is disabled until a password is configured")
    state = load_state()
    LOG.info("%s %s", APP_NAME, APP_VERSION)
    LOG.info("Web UI listening on %s:%s", BIND_ADDRESS, WEB_PORT)
    LOG.info("Advertised server: %s", public_server_info(state))
    LOG.warning("Run only on a trusted LAN. Docker socket and host storage access are security-sensitive.")
    server = ThreadingHTTPServer((BIND_ADDRESS, WEB_PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
