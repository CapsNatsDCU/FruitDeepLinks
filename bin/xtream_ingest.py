#!/usr/bin/env python3
"""Ingest configured Xtream live streams into FruitDeepLinks.

Xtream credentials are used only for API requests and tune-time URL
construction.  They are never written to SQLite or included in log output.
Only streams with a reliable start time are imported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
import xtream_team_fixtures

from xtream_transport import configure_session, curl_transport_args
from xtream_gate import AccountBusy, AccountDisabled, AccountGate
from xtream_hosts import host_configs, record_host_success

try:
    from db.preferences import get_setting
except ImportError:
    def get_setting(conn, key, fallback=None):
        return fallback


PROVIDER = "xtream"
LOGICAL_SERVICE = "xtream"
PROGRESS_PREFIX = "__FDL_PROGRESS__"
DEFAULT_TIMEOUT_SECONDS = 20
DEFAULT_CATALOG_TIMEOUT_SECONDS = 90
DEFAULT_DURATION_MINUTES = 180
MAX_CATEGORY_FETCH_WORKERS = 3
CATEGORY_FAILURE_BACKOFF_AFTER = 3
CATEGORY_FAILURE_BACKOFF_SECONDS = 5
_SAFE_EXTENSION_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
_PLACEHOLDER_LABELS = {
    "NO EVENT",
    "NO EVENT STREAMING",
    "NO STREAM",
    "OFFLINE",
    "TBA",
}
_MOTORSPORT_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_MOTORSPORT_DATE_RE = re.compile(
    r"^(?:MON|TUE|WED|THU|FRI|SAT|SUN)\s+"
    r"(?P<day>\d{1,2})\s+"
    r"(?P<month>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+"
    r"(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)\s+"
    r"(?P<timezone>[A-Z]{2,5})(?:\s*\([^)]*\))?$",
    re.IGNORECASE,
)
_MOTORSPORT_SESSIONS = {
    "RACE": "Race",
    "SPRINT": "Sprint",
    "QUALIFY": "Qualifying",
    "QUALIFYING": "Qualifying",
    "PRACTICE": "Practice",
    "PRACTICE 1": "Practice 1",
    "PRACTICE 2": "Practice 2",
    "PRACTICE 3": "Practice 3",
    "FP1": "Practice 1",
    "FP2": "Practice 2",
    "FP3": "Practice 3",
    "SPRINT QUALIFYING": "Sprint Qualifying",
    "SPRINT SHOOTOUT": "Sprint Shootout",
}
_MOTORSPORT_DURATION_MINUTES = {
    "Race": 240,
    "Sprint": 120,
    "Qualifying": 120,
    "Practice": 120,
    "Practice 1": 120,
    "Practice 2": 120,
    "Practice 3": 120,
    "Sprint Qualifying": 120,
    "Sprint Shootout": 120,
}
_SAFE_TIMEZONE_ABBREVIATIONS = {
    "EDT": timezone(timedelta(hours=-4), name="EDT"),
    "EST": timezone(timedelta(hours=-5), name="EST"),
    "UTC": timezone.utc,
    "GMT": timezone.utc,
}


class XtreamError(RuntimeError):
    """Safe-to-display Xtream failure with no credential-bearing URL."""


def emit_progress(event: str, **fields: Any) -> None:
    """Send credential-free, structured ingest progress to the refresh runner."""
    if os.getenv("FDL_REFRESH_PROGRESS") != "1":
        return
    print(
        f"{PROGRESS_PREFIX}{json.dumps({'event': event, **fields}, separators=(',', ':'))}",
        flush=True,
    )


@dataclass(frozen=True)
class XtreamConfig:
    enabled: bool
    server_url: str = field(repr=False)
    username: str = field(repr=False)
    password: str = field(repr=False)
    category_ids: tuple[str, ...]
    timezone_name: str = "UTC"
    default_duration_minutes: int = DEFAULT_DURATION_MINUTES
    event_window_days: int = 7
    fallback_server_url: Optional[str] = field(default=None, repr=False)

    def validate(self, *, require_categories: bool = True) -> None:
        if not self.enabled:
            raise XtreamError("Xtream ingestion is disabled")
        if not self.server_url:
            raise XtreamError("XTREAM_SERVER_URL is required")
        from xtream_accounts import validate_server
        validate_server(self.server_url)
        if self.fallback_server_url:
            validate_server(self.fallback_server_url)
            if self.fallback_server_url == self.server_url:
                raise XtreamError("Xtream fallback server must differ from the primary server")
        if not self.username:
            raise XtreamError("XTREAM_USERNAME is required")
        if not self.password:
            raise XtreamError("XTREAM_PASSWORD is required")
        if require_categories and not self.category_ids:
            raise XtreamError(
                "At least one Xtream category ID is required; refusing to import the full catalogue"
            )
        if self.default_duration_minutes <= 0:
            raise XtreamError("XTREAM_DEFAULT_DURATION_MINUTES must be positive")
        if self.event_window_days <= 0:
            raise XtreamError("Xtream event import window must be positive")
        try:
            ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise XtreamError(f"Unknown XTREAM_TIMEZONE: {self.timezone_name}") from exc


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() not in ("", "0", "false", "no", "off")


def parse_category_ids(value: Any) -> tuple[str, ...]:
    """Parse JSON-list, comma-separated, or iterable category configuration."""
    if value is None:
        return ()
    # db.preferences treats a digit-only string setting as JSON and therefore
    # returns an int. A single category ID is still valid configuration.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = [value]
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ()
        if raw.startswith("["):
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise XtreamError("XTREAM_CATEGORY_IDS contains invalid JSON") from exc
        else:
            value = raw.split(",")
    if not isinstance(value, (list, tuple, set)):
        raise XtreamError("XTREAM_CATEGORY_IDS must be a comma-separated string or JSON list")
    result: list[str] = []
    for item in value:
        category_id = str(item).strip()
        if category_id and category_id not in result:
            result.append(category_id)
    return tuple(result)


def _load_legacy_config(conn: Optional[sqlite3.Connection] = None,
                environ: Optional[Mapping[str, str]] = None) -> XtreamConfig:
    env = os.environ if environ is None else environ

    def setting(key: str, env_key: str, default: Any) -> Any:
        if conn is not None:
            # Respect an explicitly supplied environment in tests/CLI callers,
            # while preserving the saved-settings-first contract.
            try:
                row = conn.execute("SELECT value FROM user_preferences WHERE key=?", (f"setting:{key}",)).fetchone()
            except sqlite3.OperationalError:
                row = None
            if not row and env_key in env:
                return env[env_key]
            return get_setting(conn, key, default)
        return env.get(env_key, default)

    # Secrets intentionally have no DB/settings-UI fallback.
    username = env.get("XTREAM_USERNAME", "")
    password = env.get("XTREAM_PASSWORD", "")
    duration_raw = setting(
        "xtream_default_duration_minutes",
        "XTREAM_DEFAULT_DURATION_MINUTES",
        DEFAULT_DURATION_MINUTES,
    )
    try:
        duration = int(duration_raw)
    except (TypeError, ValueError) as exc:
        raise XtreamError("XTREAM_DEFAULT_DURATION_MINUTES must be an integer") from exc
    try:
        event_window_days = int(setting("days_ahead", "FRUIT_DAYS_AHEAD", 7))
    except (TypeError, ValueError) as exc:
        raise XtreamError("FRUIT_DAYS_AHEAD must be an integer") from exc

    enabled = _as_bool(setting("xtream_enabled", "XTREAM_ENABLED", False))

    return XtreamConfig(
        enabled=enabled,
        # Per-account URLs come from the account secret. The environment value
        # remains only for legacy single-account deployments; a saved global
        # Settings value must not override either source.
        server_url=str(env.get("XTREAM_SERVER_URL", "") or "").rstrip("/"),
        username=username,
        password=password,
        category_ids=parse_category_ids(
            setting("xtream_category_ids", "XTREAM_CATEGORY_IDS", "")
        ),
        timezone_name=str(setting("xtream_timezone", "XTREAM_TIMEZONE", "UTC") or "UTC"),
        default_duration_minutes=duration,
        event_window_days=event_window_days,
    )


def _catalog_accounts(conn: Optional[sqlite3.Connection] = None,
                      environ: Optional[Mapping[str, str]] = None):
    """Order enabled accounts by their last known health, without network I/O."""
    from xtream_accounts import load_accounts
    accounts = load_accounts(conn, environ)
    candidates = []
    for index, account in enumerate(accounts):
        enabled, health = account.enabled, "unknown"
        if conn is not None:
            try:
                row = conn.execute("SELECT enabled_override,health,fingerprint FROM xtream_account_state WHERE account_id=?", (account.id,)).fetchone()
                if row:
                    enabled = enabled and row[0] != 0
                    if row[2] == account.fingerprint:
                        health = row[1]
            except sqlite3.OperationalError:
                pass
        if enabled:
            rank = {"healthy": 0, "degraded": 1, "unknown": 2,
                    "unreachable": 3, "unhealthy": 4}.get(health, 5)
            candidates.append((rank, index, account))
    return accounts, sorted(candidates)


def load_metadata_configs(conn: Optional[sqlite3.Connection] = None,
                          environ: Optional[Mapping[str, str]] = None) -> tuple[XtreamConfig, ...]:
    """Try every enabled credential set for provider metadata, healthiest first."""
    accounts, candidates = _catalog_accounts(conn, environ)
    if candidates:
        return tuple(account.config for _, _, account in candidates)
    if accounts:
        raise XtreamError("No enabled usable Xtream accounts; test the pool in Settings")
    env = os.environ if environ is None else environ
    if env.get("XTREAM_ACCOUNTS_FILE", "").strip() or env.get("XTREAM_ACCOUNTS_JSON", "").strip():
        raise XtreamError("No Xtream accounts are configured in deployment secrets")
    return (_load_legacy_config(conn, environ),)


def load_config(conn: Optional[sqlite3.Connection] = None,
                environ: Optional[Mapping[str, str]] = None) -> XtreamConfig:
    """Select one catalogue account; streaming allocation belongs to XtreamPool."""
    accounts, candidates = _catalog_accounts(conn, environ)
    for rank, _, account in candidates:
        if rank < 4:
            return account.config
    if accounts:
        raise XtreamError("No enabled usable Xtream accounts; test the pool in Settings")
    env = os.environ if environ is None else environ
    if env.get("XTREAM_ACCOUNTS_FILE", "").strip() or env.get("XTREAM_ACCOUNTS_JSON", "").strip():
        raise XtreamError("No Xtream accounts are configured in deployment secrets")
    return _load_legacy_config(conn, environ)


def redact_credentials(text: Any, config: XtreamConfig) -> str:
    """Remove raw and URL-encoded credential values from diagnostic text."""
    redacted = str(text)
    for secret in (config.username, config.password):
        if not secret:
            continue
        for form in {secret, quote(secret, safe="")}:
            redacted = redacted.replace(form, "[REDACTED]")
    return redacted


def build_stream_url(config: XtreamConfig, stream_id: Any,
                     extension: Any = "ts") -> str:
    """Construct this provider's root-path live URL with encoded segments."""
    config.validate(require_categories=False)
    stream_id_text = str(stream_id).strip()
    if not stream_id_text:
        raise XtreamError("Xtream stream_id is required")
    extension_text = str(extension or "ts").strip().lstrip(".")
    if not _SAFE_EXTENSION_RE.fullmatch(extension_text):
        extension_text = "ts"
    return (
        f"{config.server_url}/{quote(config.username, safe='')}/"
        f"{quote(config.password, safe='')}/{quote(stream_id_text, safe='')}."
        f"{extension_text.lower()}"
    )


class XtreamClient:
    def __init__(self, config: XtreamConfig, session=None,
                 timeout: int = DEFAULT_TIMEOUT_SECONDS,
                 subprocess_runner=None, curl_binary: str = "curl",
                 catalog_timeout: Optional[int] = None):
        # Category discovery is intentionally allowed before any categories have
        # been selected. Ingestion and tune-time URL construction still call the
        # normal validation path, which refuses an accidental full catalogue import.
        config.validate(require_categories=False)
        self.config = config
        self.metadata_configs = (config,)
        self.request_gate = None
        from xtream_logging import protect_http_logs
        protect_http_logs(config)
        self.session = configure_session(session or requests.Session())
        self.timeout = timeout
        if catalog_timeout is None:
            raw_catalog_timeout = os.getenv(
                "XTREAM_CATALOG_TIMEOUT_SECONDS", str(DEFAULT_CATALOG_TIMEOUT_SECONDS)
            )
            try:
                catalog_timeout = int(raw_catalog_timeout)
            except ValueError:
                raise XtreamError("XTREAM_CATALOG_TIMEOUT_SECONDS must be an integer from 20 to 180") from None
        if not 20 <= catalog_timeout <= 180:
            raise XtreamError("XTREAM_CATALOG_TIMEOUT_SECONDS must be an integer from 20 to 180")
        self.catalog_timeout = catalog_timeout
        self.subprocess_runner = subprocess_runner or subprocess.run
        self.curl_binary = curl_binary
        self._last_request_failure: Optional[str] = None

    @staticmethod
    def _usable_payload(payload: Any, required_key: str) -> Optional[list[dict]]:
        if not isinstance(payload, list):
            return None
        rows = [
            item for item in payload
            if isinstance(item, dict) and item.get(required_key) is not None
        ]
        # An empty list is structurally valid for curl (the final transport).
        # A non-empty list with no usable objects is never safe for stale
        # reconciliation.
        if payload and not rows:
            return None
        return rows

    @staticmethod
    def _usable_epg_payload(payload: Any) -> Optional[list[dict]]:
        """Accept the common Xtream EPG envelope shapes.

        Unlike category/stream snapshots, an empty EPG list is a valid answer:
        it means the provider has no programme data for that stream.
        """
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            rows = None
            for key in ("epg_listings", "epg_list", "epg", "listings"):
                candidate = payload.get(key)
                if isinstance(candidate, list):
                    rows = candidate
                    break
            if rows is None:
                return None
        else:
            return None
        usable = [item for item in rows if isinstance(item, dict)]
        if rows and not usable:
            return None
        return usable

    def _get_with_requests(self, action: str,
                           category_id: Optional[str] = None,
                           stream_id: Optional[str] = None,
                           config: Optional[XtreamConfig] = None) -> Optional[list[dict]]:
        config = config or self.config
        params = {
            "username": config.username,
            "password": config.password,
            "action": action,
        }
        if category_id is not None:
            params["category_id"] = str(category_id)
        if stream_id is not None:
            params["stream_id"] = str(stream_id)
        # A fallback account must not inherit cookies from the first account.
        session = self.session if config is self.config else configure_session(requests.Session())
        self._last_request_failure = None
        response = None
        try:
            response = session.get(
                f"{config.server_url}/player_api.php",
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            if action in {"get_short_epg", "get_simple_data_table"}:
                # Empty EPG is authoritative and should not trigger a second
                # request through curl for every stream in the category.
                rows = self._usable_epg_payload(payload)
                if rows is not None:
                    return rows
                self._last_request_failure = "unusable EPG response"
                return None
            required_key = "category_id" if action == "get_live_categories" else "stream_id"
            rows = self._usable_payload(payload, required_key)
            # Some incompatible providers return a misleading empty list to
            # Python clients. Give curl one chance; curl may confirm the empty
            # list as the final authoritative response.
            if rows:
                return rows
            self._last_request_failure = "empty response" if rows == [] else "unusable response"
            return None
        except Exception as exc:
            # requests exceptions can embed the fully-authenticated request URL.
            # Record only a fixed failure class or HTTP status, never the text.
            status = getattr(response, "status_code", None)
            if isinstance(status, int) and 400 <= status <= 599:
                self._last_request_failure = f"HTTP {status}"
            elif isinstance(exc, requests.exceptions.Timeout):
                self._last_request_failure = "timeout"
            elif isinstance(exc, requests.exceptions.ConnectionError):
                self._last_request_failure = "connection error"
            elif isinstance(exc, ValueError):
                self._last_request_failure = "invalid JSON"
            else:
                self._last_request_failure = "request error"
            return None
        finally:
            if response is not None:
                response.close()
            if session is not self.session:
                session.close()

    def _curl_payload(self, action: Optional[str],
                       category_id: Optional[str] = None,
                       stream_id: Optional[str] = None,
                       config: Optional[XtreamConfig] = None,
                       extra_params: Optional[dict[str, str]] = None) -> Any:
        config = config or self.config
        timeout = (self.catalog_timeout if action in {
            "get_live_categories", "get_vod_categories", "get_vod_streams",
            "get_series_categories", "get_series", "get_series_info",
        } or (action == "get_live_streams" and category_id is None) else self.timeout)
        command = [
            self.curl_binary,
            "-sS",
            "-L",
            "--max-time",
            str(timeout),
            *curl_transport_args(),
            "--get",
            f"{config.server_url}/player_api.php",
            "--config", "-",
        ]
        def config_quote(value):
            return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        # Keep secrets out of process arguments as well as logs. Curl's config
        # is supplied through stdin and is never written to disk.
        secret_input = "".join(f'data-urlencode = "{key}={config_quote(value)}"\n'
                               for key, value in (("username", config.username), ("password", config.password)))
        if action:
            command.extend(("--data-urlencode", f"action={action}"))
        if category_id is not None:
            command.extend(("--data-urlencode", f"category_id={category_id}"))
        if stream_id is not None:
            command.extend(("--data-urlencode", f"stream_id={stream_id}"))
        if extra_params:
            if set(extra_params) - {"series_id", "vod_id"}:
                raise XtreamError("Unsupported Xtream metadata parameter")
            for key, value in extra_params.items():
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(value)):
                    raise XtreamError("Invalid Xtream content ID")
                command.extend(("--data-urlencode", f"{key}={value}"))
        try:
            completed = self.subprocess_runner(
                command,
                input=secret_input,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
                check=False,
            )
        except Exception:
            # File/process errors may include command arguments. Never surface
            # the original exception because those arguments contain secrets.
            raise XtreamError(
                f"Xtream curl transport could not run for action {action}"
            ) from None
        if completed.returncode != 0:
            # curl stderr can include the requested URL, so only retain its
            # credential-free exit code.
            if completed.returncode == 28:
                raise XtreamError(
                    f"Xtream provider timed out during {action} after {timeout} seconds"
                )
            raise XtreamError(
                f"Xtream curl transport failed for action {action} "
                f"with exit code {completed.returncode}"
            )
        try:
            payload = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError):
            raise XtreamError(
                f"Xtream curl transport returned invalid JSON for action {action}"
            ) from None
        return payload

    def _get_with_curl(self, action: str, category_id: Optional[str] = None,
                       stream_id: Optional[str] = None,
                       config: Optional[XtreamConfig] = None) -> list[dict]:
        payload = self._curl_payload(action, category_id, stream_id, config)
        if action in {"get_short_epg", "get_simple_data_table"}:
            rows = self._usable_epg_payload(payload)
        else:
            required_key = "category_id" if action == "get_live_categories" else "stream_id"
            rows = self._usable_payload(payload, required_key)
        if rows is None:
            raise XtreamError(
                f"Xtream curl transport returned an unusable response for action {action}"
            )
        return rows

    def _get(self, action: str, category_id: Optional[str] = None,
             stream_id: Optional[str] = None) -> list[dict]:
        from xtream_activity import quality_probe_db_path
        probe_path = quality_probe_db_path()
        if probe_path is not None:
            from server.services.xtream_quality import _require_quiet
            _require_quiet(probe_path)
        configs = self.metadata_configs
        failures: list[tuple[str, str]] = []
        for config in configs:
            self._last_request_failure = None
            try:
                with (self.request_gate.hold(config) if self.request_gate else nullcontext()) as gate_fd:
                    hosts = host_configs(config, gate_fd)
                    for host_index, host_config in hosts:
                        if probe_path is not None:
                            _require_quiet(probe_path)
                        rows = self._get_with_requests(action, category_id, stream_id, host_config)
                        if rows is not None:
                            if probe_path is not None:
                                _require_quiet(probe_path)
                            record_host_success(gate_fd, host_index)
                            self._prefer_metadata_config(config)
                            return rows
                        request_failure = self._last_request_failure or "request error"
                        if probe_path is not None:
                            _require_quiet(probe_path)
                        try:
                            rows = self._get_with_curl(action, category_id, stream_id, host_config)
                        except XtreamError as exc:
                            # Curl errors are constructed without response bodies or URLs.
                            # Redact against every account as an additional safeguard.
                            curl_failure = str(exc)
                            for account_config in configs:
                                curl_failure = redact_credentials(curl_failure, account_config)
                            failures.append((request_failure, curl_failure))
                        else:
                            if probe_path is not None:
                                _require_quiet(probe_path)
                            record_host_success(gate_fd, host_index)
                            self._prefer_metadata_config(config)
                            return rows
                    if len(configs) == 1 and len(hosts) == 1:
                        raise XtreamError(f"{curl_failure}; Python HTTP: {request_failure}") from None
            except AccountDisabled:
                failures.append(("account disabled", "provider request skipped"))
            except AccountBusy:
                failures.append(("account occupied", "provider request skipped"))
        request_counts = Counter(reason for reason, _ in failures)
        curl_counts = Counter(reason for _, reason in failures)
        def describe(counts: Counter) -> str:
            return ", ".join(f"{reason} ({count})" for reason, count in sorted(counts.items()))
        raise XtreamError(
            f"Xtream {action} failed for all enabled accounts ({len(configs)} attempted); "
            f"Python HTTP: {describe(request_counts)}; curl: {describe(curl_counts)}"
        )

    def _prefer_metadata_config(self, config: XtreamConfig) -> None:
        """Keep a working account first for the rest of this refresh/request."""
        self.metadata_configs = (config, *(item for item in self.metadata_configs if item is not config))

    def metadata_worker(self) -> "XtreamClient":
        """Give a category request its own session and account fallback order."""
        worker = XtreamClient(
            self.metadata_configs[0], timeout=self.timeout, subprocess_runner=self.subprocess_runner,
            curl_binary=self.curl_binary, catalog_timeout=self.catalog_timeout,
        )
        worker.metadata_configs = self.metadata_configs
        worker.request_gate = self.request_gate
        # Some providers set a cookie during category discovery. Copy that
        # account's session state, rather than sharing its mutable Session.
        if worker.config is self.config and isinstance(self.session, requests.Session):
            worker.session.cookies.update(self.session.cookies)
            worker.session.headers.update(self.session.headers)
        return worker

    def get_live_categories(self) -> list[dict]:
        return self._get("get_live_categories")

    def get_live_streams(self, category_id: str) -> list[dict]:
        return self._get("get_live_streams", category_id=category_id)

    def get_all_live_streams(self) -> list[dict]:
        """Request the provider's full live catalog for cross-category search."""
        return self._get("get_live_streams")

    def get_short_epg(self, stream_id: str) -> list[dict]:
        return self._get("get_short_epg", stream_id=stream_id)

    def get_epg(self, stream_id: str) -> list[dict]:
        """Full provider schedule where supported, then the existing short EPG."""
        try:
            rows = self._get("get_simple_data_table", stream_id=stream_id)
            if rows:
                return rows
        except XtreamError:
            pass
        return self.get_short_epg(stream_id)

    @staticmethod
    def _account_check_result(payload: Any) -> tuple[Optional[int], dict]:
        info = payload.get("user_info") if isinstance(payload, dict) else None
        if not isinstance(info, dict):
            return None, {"health": "unreachable", "error": "Malformed provider account response"}
        status = str(info.get("status", "")).lower()
        if str(info.get("auth", "")) == "0" or status in {"expired", "disabled", "banned", "inactive"}:
            return None, {"health": "unhealthy", "error": "Account authentication or subscription rejected"}
        if str(info.get("auth", "")) != "1" or status != "active":
            return None, {"health": "unreachable", "error": "Provider did not confirm account authorization"}
        check = {"health": "healthy", "error": None}
        # This optional Xtream field is only a snapshot. Background probes
        # require an explicit zero and skip when it is absent or malformed.
        active = info.get("active_cons")
        if not isinstance(active, bool) and active is not None and re.fullmatch(r"[0-9]{1,5}", str(active)):
            check["active_connections"] = int(active)
        try:
            maximum = int(info.get("max_connections"))
        except (ValueError, TypeError, OverflowError):
            return None, check
        return (maximum if 0 < maximum <= 10000 else None), check

    def _account_check_one_host(self, config: XtreamConfig) -> tuple[Optional[int], dict]:
        maximum = None
        check = {"health": "unreachable", "error": "Provider account check failed"}
        request_error = None
        response = None
        session = self.session if config is self.config else configure_session(requests.Session())
        try:
            response = session.get(
                f"{config.server_url}/player_api.php",
                params={"username": config.username, "password": config.password},
                timeout=self.timeout,
            )
            response.raise_for_status()
            maximum, check = self._account_check_result(response.json())
            if check["health"] != "healthy":
                request_error = "Provider did not confirm account authorization"
        except requests.Timeout:
            request_error = "Provider HTTP request timed out"
        except requests.ConnectionError:
            request_error = "Provider HTTP connection failed"
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            request_error = f"Provider HTTP {status}" if isinstance(status, int) else "Provider HTTP request was rejected"
        except Exception:
            # HTTP errors may include the authenticated URL; never retain them.
            request_error = "Provider HTTP request failed"
        finally:
            if response is not None:
                response.close()
        if check["health"] != "healthy":
            # Some providers reject Python clients with HTTP 200 and auth=0.
            # Give those responses the same single compatibility retry as an
            # HTTP error. Capacity alone never confirms authorization.
            try:
                fallback_maximum, fallback_check = self._account_check_result(self._curl_payload(None, config=config))
                # An inconclusive retry must not erase an explicit rejection:
                # the pool may keep previously authorized accounts usable when
                # metadata is temporarily unreachable.
                if fallback_check["health"] != "unreachable" or check["health"] != "unhealthy":
                    maximum, check = fallback_maximum, fallback_check
            except XtreamError as exc:
                detail = str(exc)
                if "timed out" in detail:
                    fallback_error = "Provider curl request timed out"
                elif "exit code" in detail:
                    fallback_error = "Provider curl request was rejected"
                else:
                    fallback_error = "Provider curl request failed"
                if check["health"] == "unreachable":
                    check["error"] = "; ".join(value for value in (request_error, fallback_error) if value)
            except Exception:
                if check["health"] == "unreachable":
                    check["error"] = "; ".join(value for value in (request_error, "Provider curl request failed") if value)
        if check["health"] != "healthy" and request_error and not check.get("error"):
            check["error"] = request_error
        if session is not self.session:
            session.close()
        return maximum, check

    def get_account_max_connections(self) -> Optional[int]:
        """Check configured host, then its alternate, under the caller's gate."""
        gate_fd = getattr(self, "host_gate_fd", None)
        checks = []
        hosts = host_configs(self.config, gate_fd)
        for host_index, host_config in hosts:
            maximum, check = self._account_check_one_host(host_config)
            if check["health"] == "healthy":
                record_host_success(gate_fd, host_index)
                check["host_route"] = "alternate" if host_index else "configured"
                self.last_account_check = check
                return maximum
            checks.append(check)
        self.last_account_check = {**checks[-1], "host_route": "both_failed" if len(hosts) > 1 else "configured_failed"}
        return None

    def get_probe_active_connections(self, gate_fd: int) -> Optional[int]:
        """Read one preferred host under a reserved account lease; fail closed."""
        _, config = host_configs(self.config, gate_fd)[0]
        _, check = self._account_check_one_host(config)
        return check.get("active_connections") if check["health"] == "healthy" else None


def stable_event_id(category_id: Any, stream_id: Any) -> str:
    identity = f"{PROVIDER}\0{category_id}\0{stream_id}".encode("utf-8")
    return f"xtream:{hashlib.sha256(identity).hexdigest()[:24]}"


def stable_playable_id(category_id: Any, stream_id: Any) -> str:
    return f"{stable_event_id(category_id, stream_id)}:playable"


def _configured_zone(name: str):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise XtreamError(f"Unknown XTREAM_TIMEZONE: {name}") from exc


def parse_timestamp(value: Any, timezone_name: str = "UTC") -> Optional[datetime]:
    """Parse explicit epoch/ISO timestamps without guessing a calendar date."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        number = float(value)
        if number > 10_000_000_000:  # milliseconds
            number /= 1000
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %I:%M %p"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_configured_zone(timezone_name))
    return parsed.astimezone(timezone.utc)


_NAME_SEPARATOR = r"[\sT|\-–—]+"
_NAME_TIME = (
    r"(?:"
    r"(?P<hour12>0?[1-9]|1[0-2])"
    r"(?::(?P<minute12>[0-5]\d)(?::(?P<second12>[0-5]\d))?)?"
    r"\s*(?P<ampm>AM|PM)"
    r"|"
    r"(?P<hour24>[01]?\d|2[0-3]):(?P<minute24>[0-5]\d)"
    r"(?::(?P<second24>[0-5]\d))?(?!\s*(?:AM|PM))"
    r")"
)
_NAME_TIME_PATTERNS = (
    (
        "iso",
        re.compile(
            rf"(?<!\d)(?P<year>\d{{4}})-(?P<month>\d{{1,2}})-(?P<day>\d{{1,2}})"
            rf"{_NAME_SEPARATOR}{_NAME_TIME}",
            re.IGNORECASE,
        ),
    ),
    (
        "us_with_year",
        re.compile(
            rf"(?<!\d)(?P<month>\d{{1,2}})/(?P<day>\d{{1,2}})/(?P<year>\d{{4}})"
            rf"{_NAME_SEPARATOR}{_NAME_TIME}",
            re.IGNORECASE,
        ),
    ),
    (
        "us_without_year",
        re.compile(
            rf"(?<![\d/])(?P<month>\d{{1,2}})/(?P<day>\d{{1,2}})"
            rf"{_NAME_SEPARATOR}{_NAME_TIME}",
            re.IGNORECASE,
        ),
    ),
    (
        "textual_month_without_year",
        re.compile(
            rf"(?<![A-Z])(?:MON|TUE|WED|THU|FRI|SAT|SUN)?\.?\s*"
            rf"(?P<month_name>JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|"
            rf"JUN(?:E)?|JUL(?:Y)?|AUG(?:UST)?|SEP(?:TEMBER)?|OCT(?:OBER)?|"
            rf"NOV(?:EMBER)?|DEC(?:EMBER)?)\s+(?P<day>\d{{1,2}})"
            rf"{_NAME_SEPARATOR}{_NAME_TIME}",
            re.IGNORECASE,
        ),
    ),
)

_STOP_TIMESTAMP_RE = re.compile(
    r"\bstop\s*:\s*(?P<value>\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)",
    re.IGNORECASE,
)


def _time_from_name_match(match: re.Match) -> tuple[int, int, int]:
    if match.group("hour12") is not None:
        hour = int(match.group("hour12"))
        minute = int(match.group("minute12") or 0)
        if match.group("ampm").upper() == "AM":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return hour, minute, int(match.group("second12") or 0)
    return (
        int(match.group("hour24")),
        int(match.group("minute24")),
        int(match.group("second24") or 0),
    )


def _reference_in_zone(now: Optional[datetime], zone: ZoneInfo) -> datetime:
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=zone)
    return reference.astimezone(zone)


def _infer_yearless_datetime(
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    zone,
    now: Optional[datetime],
    event_window_days: int,
) -> Optional[datetime]:
    """Apply the shared previous/current/next-year window inference."""
    reference = _reference_in_zone(now, zone)
    candidates: list[datetime] = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            candidates.append(datetime(year, month, day, hour, minute, second, tzinfo=zone))
        except ValueError:
            continue
    if not candidates:
        return None
    closest = min(
        candidates,
        key=lambda candidate: (
            abs((candidate - reference).total_seconds()),
            0 if candidate >= reference else 1,
        ),
    )
    if abs(closest - reference) > timedelta(days=max(1, event_window_days)):
        return None
    return closest.astimezone(timezone.utc)


def _is_within_event_window(
    value: datetime, now: Optional[datetime], event_window_days: int
) -> bool:
    """Use one bounded policy for provider timestamps and name-derived dates."""
    reference = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return abs(value - reference) <= timedelta(days=max(1, event_window_days))


def parse_stop_from_name(name: Any, timezone_name: str = "UTC") -> Optional[datetime]:
    """Read an explicit provider ``stop:`` timestamp embedded in a stream name."""
    match = _STOP_TIMESTAMP_RE.search(str(name or ""))
    return parse_timestamp(match.group("value"), timezone_name) if match else None


def is_placeholder_stream_name(name: Any) -> bool:
    """Conservatively match exact pipe-delimited placeholder labels."""
    for segment in str(name or "").split("|"):
        normalized = re.sub(r"^[\s\-–—_]+|[\s\-–—_]+$", "", segment).upper()
        normalized = " ".join(normalized.split())
        if normalized in _PLACEHOLDER_LABELS:
            return True
    return False


def normalize_motorsport_session(value: Any) -> Optional[str]:
    normalized = " ".join(str(value or "").strip().upper().split())
    return _MOTORSPORT_SESSIONS.get(normalized)


def identify_motorsport_series(category_name: Any, stream_name: Any) -> Optional[dict[str, str]]:
    """Identify a series from the stream title, never category membership alone."""
    text = str(stream_name or "")
    if re.search(r"(?<![A-Z0-9])F\s*1(?![A-Z0-9])", text, re.IGNORECASE) or re.search(
        r"\bFORMULA\s+(?:1|ONE)\b", text, re.IGNORECASE
    ):
        return {"series": "Formula 1", "series_code": "F1"}
    return None


def _display_words(value: str) -> str:
    return " ".join(part.capitalize() for part in value.strip().split())


def parse_motorsport_stream(
    name: Any,
    category_name: Any,
    timezone_name: str = "UTC",
    now: Optional[datetime] = None,
    event_window_days: int = 7,
) -> Optional[dict[str, Any]]:
    """Parse the observed pipe-delimited F1 PPV event-name format.

    The session/date helpers are series-neutral so future observed formats can
    reuse them. For now, series identification intentionally supports only F1;
    no FloRacing/NASCAR/etc. syntax is guessed without real samples.
    """
    text = str(name or "").strip()
    if not text or is_placeholder_stream_name(text):
        return None
    series = identify_motorsport_series(category_name, text)
    if series is None:
        return None

    segments = [segment.strip() for segment in text.split("|") if segment.strip()]
    for index, segment in enumerate(segments):
        date_match = _MOTORSPORT_DATE_RE.fullmatch(segment)
        if not date_match or index == 0:
            continue
        event_segment = segments[index - 1]
        if ":" not in event_segment:
            continue
        location_raw, session_raw = event_segment.rsplit(":", 1)
        session = normalize_motorsport_session(session_raw)
        location = _display_words(location_raw)
        if not location or session is None:
            continue

        timezone_abbreviation = date_match.group("timezone").upper()
        zone = _SAFE_TIMEZONE_ABBREVIATIONS.get(timezone_abbreviation)
        timezone_source = "name_abbreviation"
        if zone is None:
            zone = _configured_zone(timezone_name)
            timezone_source = "configured_timezone_fallback"
        start = _infer_yearless_datetime(
            _MOTORSPORT_MONTHS[date_match.group("month").upper()],
            int(date_match.group("day")),
            int(date_match.group("hour")),
            int(date_match.group("minute")),
            0,
            zone,
            now,
            event_window_days,
        )
        if start is None:
            return None
        return {
            **series,
            "sport": "Motorsports",
            "location": location,
            "event_name": location,
            "session_type": session,
            "start": start,
            "timezone_abbreviation": timezone_abbreviation,
            "timezone_source": timezone_source,
            "display_title": f"{series['series_code']} - {location} - {session}",
        }
    return None


def parse_start_from_name(
    name: Any,
    timezone_name: str = "UTC",
    now: Optional[datetime] = None,
    event_window_days: int = 7,
) -> Optional[datetime]:
    """Parse a provider name only when it contains a calendar date and time.

    Names may use an explicit year or an ``M/D`` date. For yearless names,
    candidates in the previous, current, and next year are compared in the
    configured provider timezone. The closest candidate must fall within the
    configured event-import window, preventing a blind current-year choice at
    New Year. Completely date-free names remain unparseable.
    """
    text = str(name or "")
    zone = _configured_zone(timezone_name)
    reference = _reference_in_zone(now, zone)
    # Some PPV slots publish an explicit weekday/day/month clock in its own
    # pipe segment. Reuse the bounded year inference and accept only known
    # timezone abbreviations; the displayed EDT/EST may differ from the
    # account's configured timezone.
    for segment in text.split("|"):
        dated = _MOTORSPORT_DATE_RE.fullmatch(segment.strip())
        if dated:
            dated_zone = _SAFE_TIMEZONE_ABBREVIATIONS.get(dated.group("timezone").upper())
            if dated_zone is None:
                return None
            return _infer_yearless_datetime(
                _MOTORSPORT_MONTHS[dated.group("month").upper()],
                int(dated.group("day")), int(dated.group("hour")),
                int(dated.group("minute")), 0, dated_zone, now,
                event_window_days,
            )
    for date_kind, pattern in _NAME_TIME_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        month = int(match.group("month")) if match.groupdict().get("month") else _MOTORSPORT_MONTHS[
            match.group("month_name")[:3].upper()
        ]
        day = int(match.group("day"))
        hour, minute, second = _time_from_name_match(match)

        if date_kind not in {"us_without_year", "textual_month_without_year"}:
            clock_zone = zone
            if date_kind == "iso" and "|" in match.group():
                # Some feeds use separate date and clock fields and print the
                # clock's timezone in parentheses before the next pipe.
                suffix = re.match(r"\s*\(([a-zA-Z]{2,5})\)\s*(?:\||$)", text[match.end():])
                if suffix:
                    clock_zone = _SAFE_TIMEZONE_ABBREVIATIONS.get(suffix[1].upper())
                    if clock_zone is None:
                        return None
            try:
                parsed = datetime(
                    int(match.group("year")), month, day, hour, minute, second, tzinfo=clock_zone
                )
            except ValueError:
                return None
            parsed_utc = parsed.astimezone(timezone.utc)
            return parsed_utc if _is_within_event_window(parsed_utc, now, event_window_days) else None

        return _infer_yearless_datetime(
            month, day, hour, minute, second, zone, reference, event_window_days
        )
    return None


def _first_timestamp(stream: Mapping[str, Any], keys: Iterable[str],
                     timezone_name: str) -> Optional[datetime]:
    for key in keys:
        parsed = parse_timestamp(stream.get(key), timezone_name)
        if parsed is not None:
            return parsed
    return None


def normalize_stream(stream: Mapping[str, Any], category_id: str,
                     category_name: str, config: XtreamConfig,
                     now: Optional[datetime] = None, *, team_fixtures=None) -> Optional[dict[str, Any]]:
    stream_id = stream.get("stream_id")
    original_name = str(stream.get("name") or "").strip()
    epg = stream.get("xtream_epg") or {}
    epg_title = _usable_epg_title(stream)
    source_name = epg_title or original_name
    if stream_id is None or not source_name:
        return None
    if is_placeholder_stream_name(original_name) and not epg_title:
        return None
    timing_stream = dict(stream)
    if isinstance(epg, Mapping):
        timing_stream.setdefault("epg_start", _epg_text(epg, _EPG_START_KEYS))
        timing_stream.setdefault("epg_end", _epg_text(epg, _EPG_END_KEYS))

    motorsport = parse_motorsport_stream(
        original_name or source_name,
        category_name,
        config.timezone_name,
        now=now,
        event_window_days=config.event_window_days,
    )

    provider_start = _first_timestamp(
        timing_stream,
        ("epg_start", "start_timestamp", "start_utc", "start_time", "event_start"),
        config.timezone_name,
    )
    start = provider_start or (motorsport or {}).get("start")
    if start is None:
        # A short EPG response often upgrades a generic PPV slot into the
        # actual matchup but omits separate start_timestamp fields.  Retain
        # the stream-name parser as the first fallback, then parse that real
        # EPG title.  This remains bounded by the configured event window;
        # it does not turn a date-free channel label into a scheduled event.
        start = parse_start_from_name(
            original_name,
            config.timezone_name,
            now=now,
            event_window_days=config.event_window_days,
        )
        if start is None and epg_title and epg_title != original_name:
            start = parse_start_from_name(
                epg_title,
                config.timezone_name,
                now=now,
                event_window_days=config.event_window_days,
            )
    team_fixture = None
    if team_fixtures and (not epg_title or epg_title == original_name):
        team_fixture = xtream_team_fixtures.match(
            team_fixtures, original_name, category_name, start,
            now or datetime.now(timezone.utc), _configured_zone(config.timezone_name))
    listed_start = start
    if team_fixture and not provider_start:
        start = team_fixture[2]
    if start is None or not _is_within_event_window(start, now, config.event_window_days):
        return None

    end = _first_timestamp(
        timing_stream,
        ("epg_end", "end_timestamp", "end_utc", "end_time", "event_end"),
        config.timezone_name,
    ) or parse_stop_from_name(original_name, config.timezone_name)
    duration_inferred = end is None or end <= start
    if duration_inferred:
        inferred_minutes = (
            _MOTORSPORT_DURATION_MINUTES.get(motorsport["session_type"])
            if motorsport else None
        ) or config.default_duration_minutes
        end = start + timedelta(minutes=inferred_minutes)

    seen = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    event_id = stable_event_id(category_id, stream_id)
    extension = str(stream.get("container_extension") or "ts").lstrip(".")
    if not _SAFE_EXTENSION_RE.fullmatch(extension):
        extension = "ts"
    icon = stream.get("stream_icon") or None
    epg_channel_id = stream.get("epg_channel_id") or stream.get("epg_id") or None
    broadcast_name = (
        _epg_text(epg, _BROADCAST_KEYS) if isinstance(epg, Mapping) else ""
    ) or _epg_text(stream, _BROADCAST_KEYS) or category_name
    metadata = {
        "provider": PROVIDER,
        "stream_id": str(stream_id),
        "category_id": str(category_id),
        "category_name": category_name,
        "original_stream_name": original_name,
        "broadcast_name": broadcast_name or None,
        "epg_title": epg_title or None,
        "epg_description": (
            _epg_text(epg, _EPG_DESCRIPTION_KEYS) if isinstance(epg, Mapping) else None
        ),
        "epg_start": timing_stream.get("epg_start"),
        "epg_end": timing_stream.get("epg_end"),
        "epg_id": stream.get("epg_id"),
        "stream_icon": icon,
        "epg_channel_id": epg_channel_id,
        "container_extension": extension,
        "duration_inferred": duration_inferred,
        "timing_source": (
            "motorsport_session_default" if duration_inferred and motorsport
            else "default_duration" if duration_inferred else "provider"
        ),
    }
    if motorsport:
        metadata.update({
            "sport": "motorsports",
            "series": motorsport["series"],
            "series_code": motorsport["series_code"],
            "event_name": motorsport["event_name"],
            "location": motorsport["location"],
            "session_type": motorsport["session_type"],
            "timezone_abbreviation": motorsport["timezone_abbreviation"],
            "timezone_source": motorsport["timezone_source"],
        })
    display_title = motorsport["display_title"] if motorsport else source_name
    epg_description = metadata.get("epg_description")
    classifications = [
        {"type": "provider_category", "value": category_name or str(category_id)}
    ]
    genres = ["Sports"]
    if team_fixture:
        league, game, kickoff = team_fixture
        sport = xtream_team_fixtures.LEAGUES[league][1]
        metadata.update(sport=sport, league=league, fixture_id=game["id"], kickoff_utc=kickoff.isoformat(),
                        competitors=[{"name": game[role][0], "homeAway": role} for role in ("away", "home")])
        if not provider_start:
            metadata["timing_source"] = "provider_matchup_and_fixture_time"
            if listed_start:
                metadata["listed_start_utc"] = listed_start.isoformat()
        classifications.extend([{"type": "league", "value": league}, {"type": "sport", "value": sport}])
        display_title = f"{game['away'][0]} at {game['home'][0]}"
    if motorsport:
        classifications.extend([
            {"type": "sport", "value": motorsport["sport"]},
            {"type": "league", "value": motorsport["series"]},
            {"type": "motorsport_series", "value": motorsport["series"]},
            {"type": "event_location", "value": motorsport["location"]},
            {"type": "session_type", "value": motorsport["session_type"]},
        ])
        genres.append("Motorsports")
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    runtime_secs = int((end - start).total_seconds())
    return {
        "event": {
            "id": event_id,
            "pvid": event_id,
            "slug": f"xtream-{stream_id}",
            "title": display_title,
            "title_brief": display_title,
            "synopsis": (
                f"{motorsport['series']} {motorsport['location']} {motorsport['session_type']}."
                if motorsport else epg_description or f"Xtream live event from {category_name or 'configured category'}."
            ),
            "synopsis_brief": display_title,
            "channel_name": category_name or "Xtream",
            "channel_provider_id": str(category_id),
            "airing_type": "live",
            "classification_json": json.dumps(classifications),
            "genres_json": json.dumps(genres),
            "content_segments_json": "[]",
            "is_free": 0,
            "is_premium": 1,
            "runtime_secs": runtime_secs,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start_utc": start.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "end_utc": end.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "created_ms": int(seen.timestamp() * 1000),
            "created_utc": seen.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "hero_image_url": icon,
            "last_seen_utc": seen.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "raw_attributes_json": json.dumps(metadata, separators=(",", ":")),
        },
        "playable": {
            "event_id": event_id,
            "playable_id": stable_playable_id(category_id, stream_id),
            "provider": PROVIDER,
            "service_name": "Xtream IPTV",
            "logical_service": LOGICAL_SERVICE,
            "deeplink_play": None,
            "deeplink_open": None,
            "http_deeplink_url": None,
            "playable_url": None,
            "stream_url": None,
            "stream_id": str(stream_id),
            "stream_extension": extension,
            "stream_metadata_json": json.dumps(metadata, separators=(",", ":")),
            "title": display_title,
            "content_id": str(epg_channel_id or stream_id),
            "priority": 24,
            "created_utc": seen.isoformat(timespec="seconds").replace("+00:00", "Z"),
        },
    }


def ensure_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY, pvid TEXT, slug TEXT, title TEXT, title_brief TEXT,
        synopsis TEXT, synopsis_brief TEXT, channel_name TEXT, channel_provider_id TEXT,
        airing_type TEXT, classification_json TEXT, genres_json TEXT, content_segments_json TEXT,
        is_free INTEGER, is_premium INTEGER, runtime_secs INTEGER, start_ms INTEGER, end_ms INTEGER,
        start_utc TEXT, end_utc TEXT, created_ms INTEGER, created_utc TEXT,
        hero_image_url TEXT, normalized_name TEXT, last_seen_utc TEXT, raw_attributes_json TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS playables (
        event_id TEXT NOT NULL, playable_id TEXT NOT NULL, provider TEXT,
        service_name TEXT, logical_service TEXT, deeplink_play TEXT, deeplink_open TEXT,
        http_deeplink_url TEXT, playable_url TEXT, title TEXT, content_id TEXT,
        priority INTEGER DEFAULT 0, created_utc TEXT,
        PRIMARY KEY (event_id, playable_id),
        FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS event_images (
        event_id TEXT, img_type TEXT, url TEXT,
        PRIMARY KEY (event_id, img_type, url))""")

    event_existing = {row[1] for row in cur.execute("PRAGMA table_info(events)")}
    if "normalized_name" not in event_existing:
        cur.execute("ALTER TABLE events ADD COLUMN normalized_name TEXT")
    existing = {row[1] for row in cur.execute("PRAGMA table_info(playables)")}
    additions = {
        "service_name": "TEXT", "logical_service": "TEXT",
        "http_deeplink_url": "TEXT", "espn_graph_id": "TEXT", "locale": "TEXT",
        "stream_url": "TEXT", "stream_id": "TEXT", "stream_extension": "TEXT",
        "stream_metadata_json": "TEXT",
    }
    for column, declaration in additions.items():
        if column not in existing:
            cur.execute(f"ALTER TABLE playables ADD COLUMN {column} {declaration}")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_playables_stream_id ON playables(provider, stream_id)")
    conn.commit()


_EVENT_COLUMNS = (
    "id", "pvid", "slug", "title", "title_brief", "synopsis", "synopsis_brief",
    "channel_name", "channel_provider_id", "airing_type", "classification_json",
    "genres_json", "content_segments_json", "is_free", "is_premium", "runtime_secs",
    "start_ms", "end_ms", "start_utc", "end_utc", "created_ms", "created_utc",
    "hero_image_url", "normalized_name", "last_seen_utc", "raw_attributes_json",
)
_PLAYABLE_COLUMNS = (
    "event_id", "playable_id", "provider", "service_name", "logical_service",
    "deeplink_play", "deeplink_open", "http_deeplink_url", "playable_url",
    "stream_url", "stream_id", "stream_extension", "stream_metadata_json",
    "title", "content_id", "priority", "created_utc",
)


def _upsert(conn: sqlite3.Connection, table: str, columns: tuple[str, ...],
            values: Mapping[str, Any], conflict: str) -> None:
    placeholders = ",".join("?" for _ in columns)
    update_parts = []
    for column in columns:
        if column in conflict.split(","):
            continue
        # normalized_name is an operator-owned override. Provider refreshes do
        # not send it, so a NULL incoming value must never erase it.
        if table == "events" and column == "normalized_name":
            update_parts.append(f"{column}=COALESCE(excluded.{column},{table}.{column})")
        else:
            update_parts.append(f"{column}=excluded.{column}")
    updates = ",".join(update_parts)
    conn.execute(
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT({conflict}) DO UPDATE SET {updates}",
        tuple(values.get(column) for column in columns),
    )


def ingest_payload(conn: sqlite3.Connection, categories: list[dict],
                   streams_by_category: Mapping[str, list[dict]], config: XtreamConfig,
                   now: Optional[datetime] = None,
                   reconciled_category_ids: Optional[Iterable[str]] = None,
                   progress_callback=None, reconcile_persistent: bool = True) -> dict[str, Any]:
    """Normalize and atomically upsert the categories in this snapshot."""
    ensure_schema(conn)
    selected = set(config.category_ids)
    team_fixtures = xtream_team_fixtures.load(conn, now or datetime.now(timezone.utc))
    partial_reconcile = reconciled_category_ids is not None
    reconciled = (
        {str(category_id) for category_id in reconciled_category_ids}
        if partial_reconcile else selected
    )
    category_names = {
        str(item.get("category_id")): str(item.get("category_name") or "Xtream")
        for item in categories
        if item.get("category_id") is not None and str(item.get("category_id")) in selected
    }
    observed_playable_ids: set[str] = set()
    normalized_playable_ids: set[str] = set()
    imported_event_ids: set[str] = set()
    imported = skipped = skipped_placeholder = 0
    category_stats = {
        category_id: {
            "category_id": category_id,
            "category_name": category_names.get(category_id, "Xtream"),
            "streams_fetched": len(streams_by_category.get(category_id, [])),
            "events_recognized": 0,
            "skipped_placeholder": 0,
            "skipped_unparseable": 0,
        }
        for category_id in config.category_ids
        if category_id in reconciled
    }

    try:
        conn.execute("BEGIN")
        for category_id in config.category_ids:
            if category_id not in reconciled:
                continue
            category_stat = category_stats[category_id]
            if progress_callback:
                progress_callback(category_id, "normalizing", streams_fetched=category_stat["streams_fetched"],
                                  detail="Importing events")
            for stream in streams_by_category.get(category_id, []):
                stream_id = stream.get("stream_id")
                if stream_id is not None:
                    observed_playable_ids.add(stable_playable_id(category_id, stream_id))
                placeholder_without_epg = (
                    is_placeholder_stream_name(stream.get("name"))
                    and not _usable_epg_title(stream)
                )
                normalized = normalize_stream(
                    stream, category_id, category_names.get(category_id, "Xtream"), config, now,
                    team_fixtures=team_fixtures,
                )
                if normalized is None:
                    if placeholder_without_epg:
                        skipped_placeholder += 1
                        category_stat["skipped_placeholder"] += 1
                    else:
                        skipped += 1
                        category_stat["skipped_unparseable"] += 1
                    continue
                _upsert(conn, "events", _EVENT_COLUMNS, normalized["event"], "id")
                _upsert(conn, "playables", _PLAYABLE_COLUMNS, normalized["playable"],
                        "event_id,playable_id")
                imported_event_ids.add(normalized["event"]["id"])
                normalized_playable_ids.add(normalized["playable"]["playable_id"])
                imported += 1
                category_stat["events_recognized"] += 1

        prior = conn.execute(
            "SELECT p.event_id, p.playable_id, p.stream_metadata_json, e.raw_attributes_json "
            "FROM playables p LEFT JOIN events e ON e.id=p.event_id WHERE p.provider = ?",
            (PROVIDER,),
        ).fetchall()

        def category_in_scope(playable_metadata, event_metadata) -> bool:
            if not partial_reconcile:
                return True
            for value in (playable_metadata, event_metadata):
                try:
                    metadata = json.loads(value or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(metadata, Mapping) and str(metadata.get("category_id") or "") in reconciled:
                    return True
            # Unknown legacy provenance must survive a partial provider
            # snapshot; deleting it would pretend an unfetched category was
            # authoritatively empty.
            return False

        stale_rows = [
            (event_id, playable_id)
            for event_id, playable_id, playable_metadata, event_metadata in prior
            if playable_id not in normalized_playable_ids
            and category_in_scope(playable_metadata, event_metadata)
        ]
        for event_id, playable_id in stale_rows:
            conn.execute(
                "DELETE FROM playables WHERE event_id = ? AND playable_id = ? AND provider = ?",
                (event_id, playable_id, PROVIDER),
            )
        for event_id in {row[0] for row in stale_rows}:
            remaining = conn.execute(
                "SELECT 1 FROM playables WHERE event_id = ? LIMIT 1", (event_id,)
            ).fetchone()
            raw_row = conn.execute(
                "SELECT raw_attributes_json FROM events WHERE id = ?", (event_id,)
            ).fetchone()
            if remaining or not raw_row:
                continue
            try:
                owned = json.loads(raw_row[0] or "{}").get("provider") == PROVIDER
            except (TypeError, json.JSONDecodeError):
                owned = False
            if owned:
                conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    result: dict[str, Any] = {
        "observed_upstream": len(observed_playable_ids),
        "normalized": len(normalized_playable_ids),
        "imported": imported,
        "skipped_placeholder": skipped_placeholder,
        "skipped_unparseable": skipped,
        "stale_removed": len(stale_rows),
        "category_results": [category_stats[category_id] for category_id in config.category_ids
                             if category_id in category_stats],
        "event_ids": sorted(imported_event_ids),
    }
    # Persistent rows use the same category snapshot but remain separate from
    # dynamic events/playables. A reconciliation problem must never delete a
    # saved channel or affect non-Xtream data.
    if reconcile_persistent:
        from server.services.xtream_persistent import reconcile_channels
        result.update(reconcile_channels(conn, streams_by_category, category_names))
    return result


_EPG_TITLE_KEYS = ("title", "name", "program_name", "event_title")
_EPG_DESCRIPTION_KEYS = ("description", "desc", "plot", "synopsis")
_EPG_START_KEYS = ("start_timestamp", "start", "start_time", "begin")
_EPG_END_KEYS = ("stop_timestamp", "end_timestamp", "stop", "end", "end_time")
_BROADCAST_KEYS = (
    "broadcast_name", "broadcaster", "network_name", "network",
    "broadcast", "channel_name", "channel", "service_name",
)


def _epg_text(listing: Mapping[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = listing.get(key)
        if isinstance(value, Mapping):
            for nested_key in ("name", "display_name", "displayName", "title", "label"):
                nested = value.get(nested_key)
                if nested is not None and str(nested).strip():
                    return str(nested).strip()
        elif value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _usable_epg_title(stream: Mapping[str, Any]) -> str:
    """Return a real EPG programme title, never a provider placeholder."""
    epg = stream.get("xtream_epg") or {}
    if not isinstance(epg, Mapping):
        return ""
    title = _epg_text(epg, _EPG_TITLE_KEYS)
    return "" if is_placeholder_stream_name(title) else title


def _epg_has_matchup(title: str) -> bool:
    return bool(re.search(r"(?:@|\b(?:at|vs?\.?|versus)\b)", title, re.IGNORECASE))


def _select_epg_listing(stream: Mapping[str, Any], listings: Iterable[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """Choose the most match-like row from a short EPG response."""
    stream_tokens = set(re.findall(r"[a-z0-9]+", str(stream.get("name") or "").lower()))
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for index, listing in enumerate(listings):
        if not isinstance(listing, Mapping):
            continue
        title = _epg_text(listing, _EPG_TITLE_KEYS)
        if not title or is_placeholder_stream_name(title):
            continue
        title_tokens = set(re.findall(r"[a-z0-9]+", title.lower()))
        overlap = len(stream_tokens & title_tokens)
        score = (100 if _epg_has_matchup(title) else 0) + min(overlap, 20)
        # Xtream normally returns the current programme first. Index is only a
        # tie-breaker after matchup/stream-name evidence.
        candidates.append((score, -index, dict(listing)))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], item[1]))[2]


def _enrich_streams_with_epg(client: XtreamClient,
                             streams_by_category: dict[str, list[dict]],
                             progress_callback=None, epg_cache=None,
                             provider_state=None) -> None:
    get_short_epg = getattr(client, "get_short_epg", None)
    if not callable(get_short_epg):
        return

    if epg_cache is None:
        epg_cache = {}
    if provider_state is None:
        provider_state = {"failed": False}
    for category_id, streams in streams_by_category.items():
        enriched_count = 0
        if progress_callback and not provider_state["failed"]:
            progress_callback(category_id, "enriching", streams_fetched=len(streams),
                              detail="Checking short EPG")
        for index, stream in enumerate(streams):
            if provider_state["failed"]:
                break
            stream_id = stream.get("stream_id")
            if stream_id is None:
                continue
            cache_key = str(stream_id)
            if cache_key not in epg_cache:
                try:
                    epg_cache[cache_key] = list(get_short_epg(cache_key) or [])
                except XtreamError:
                    # A provider that does not expose get_short_epg should not
                    # make the rest of the live snapshot disappear. Stop
                    # retrying the same unsupported endpoint for every stream.
                    provider_state["failed"] = True
                    break
            selected = _select_epg_listing(stream, epg_cache[cache_key])
            if not selected:
                continue
            enriched = dict(stream)
            enriched["xtream_epg"] = selected
            enriched["epg_title"] = _epg_text(selected, _EPG_TITLE_KEYS)
            enriched["epg_description"] = _epg_text(selected, _EPG_DESCRIPTION_KEYS)
            enriched["epg_start"] = _epg_text(selected, _EPG_START_KEYS)
            enriched["epg_end"] = _epg_text(selected, _EPG_END_KEYS)
            enriched["epg_id"] = (
                selected.get("epg_id") or selected.get("id")
                or enriched.get("epg_id")
            )
            streams[index] = enriched
            enriched_count += 1
        if progress_callback:
            progress_callback(category_id, "ready", streams_fetched=len(streams),
                              epg_enriched=enriched_count,
                              detail=("Short EPG unavailable; awaiting import" if provider_state["failed"]
                                      else "EPG checked; awaiting import"))
        if provider_state["failed"]:
            break


def fetch_snapshot(client: XtreamClient, config: XtreamConfig,
                   diagnostics: Optional[dict[str, Any]] = None,
                   progress_reporter=None,
                   on_category_ready=None) -> tuple[list[dict], dict[str, list[dict]]]:
    categories = client.get_live_categories()
    available = {str(item.get("category_id")) for item in categories}
    category_names = {
        str(item.get("category_id")): str(item.get("category_name") or "Xtream")
        for item in categories if item.get("category_id") is not None
    }
    missing = [category_id for category_id in config.category_ids if category_id not in available]
    available_selected = [category_id for category_id in config.category_ids if category_id in available]
    selected_order = {category_id: index for index, category_id in enumerate(available_selected)}
    if progress_reporter:
        progress_reporter("xtream_categories_start", categories=[
            {"category_id": category_id, "category_name": category_names.get(category_id, "Xtream"),
             "status": "queued"}
            for category_id in config.category_ids
        ])
        for category_id in missing:
            progress_reporter("xtream_category_update", category_id=category_id, status="unavailable",
                              detail="Not returned by provider")
    if not available_selected:
        raise XtreamError("None of the configured Xtream category IDs are currently available")

    streams: dict[str, list[dict]] = {}
    failed: set[str] = set()
    consecutive_failures = 0
    epg_cache: dict[str, list[dict]] = {}
    epg_state = {"failed": False}

    def report_epg(category_id: str, status: str, **fields: Any) -> None:
        if progress_reporter:
            progress_reporter("xtream_category_update", category_id=category_id,
                              status=status, **fields)

    def ready(category_id: str, rows: list[dict]) -> None:
        if on_category_ready:
            on_category_ready(category_id, category_names[category_id], rows)

    def started_fetch(category_id: str) -> None:
        if progress_reporter:
            progress_reporter("xtream_category_update", category_id=category_id, status="fetching",
                              started_at=datetime.now(timezone.utc).isoformat())

    def fetched(category_id: str, rows: list[dict]) -> None:
        streams[category_id] = rows
        if progress_reporter:
            progress_reporter("xtream_category_update", category_id=category_id, status="fetched",
                              streams_fetched=len(rows), detail="Snapshot received")

    def failed_fetch(category_id: str, exc: XtreamError) -> None:
        failed.add(category_id)
        detail = str(exc)
        for account_config in getattr(client, "metadata_configs", (config,)):
            detail = redact_credentials(detail, account_config)
        print(f"Xtream category {json.dumps(category_id)} fetch failed: {detail}", flush=True)
        if progress_reporter:
            progress_reporter("xtream_category_update", category_id=category_id, status="failed",
                              finished_at=datetime.now(timezone.utc).isoformat(), detail=detail)

    def back_off_if_needed() -> None:
        nonlocal consecutive_failures
        if consecutive_failures >= CATEGORY_FAILURE_BACKOFF_AFTER:
            print(f"Xtream category fetch backing off {CATEGORY_FAILURE_BACKOFF_SECONDS}s "
                  f"after {consecutive_failures} consecutive failures", flush=True)
            time.sleep(CATEGORY_FAILURE_BACKOFF_SECONDS)
            consecutive_failures = 0

    if type(client) is XtreamClient and len(available_selected) > 1:
        # The provider calls are network-bound. Never share a requests.Session
        # or the mutable metadata account order between worker threads. Custom
        # client implementations keep their existing sequential behavior.
        def fetch_with_worker(category_id: str) -> list[dict]:
            worker = client.metadata_worker()
            try:
                return worker.get_live_streams(category_id)
            finally:
                worker.session.close()

        # Keep the total number of provider metadata calls at three: two
        # category fetches can continue while one worker checks short EPG.
        fetch_workers = min(MAX_CATEGORY_FETCH_WORKERS - 1, len(available_selected))
        epg_client = client.metadata_worker()
        try:
            with (ThreadPoolExecutor(max_workers=fetch_workers) as fetch_executor,
                    ThreadPoolExecutor(max_workers=1) as epg_executor):
                remaining_categories = list(available_selected)
                retry_categories = []
                retried = set()
                pending_fetch = {}
                pending_epg = {}
                backoff_pending = False

                def enrich_category(category_id: str, rows: list[dict]) -> list[dict]:
                    _enrich_streams_with_epg(
                        epg_client, {category_id: rows}, progress_callback=report_epg,
                        epg_cache=epg_cache, provider_state=epg_state,
                    )
                    return rows

                def submit_next() -> None:
                    if remaining_categories and not backoff_pending:
                        category_id = remaining_categories.pop(0)
                        started_fetch(category_id)
                        pending_fetch[fetch_executor.submit(fetch_with_worker, category_id)] = category_id

                for _ in range(fetch_workers):
                    submit_next()
                while pending_fetch or pending_epg or remaining_categories or retry_categories:
                    if pending_fetch or pending_epg:
                        done, _ = wait(set(pending_fetch) | set(pending_epg), return_when=FIRST_COMPLETED)
                    else:
                        done = set()
                    for future in sorted(done & pending_fetch.keys(),
                                         key=lambda item: selected_order[pending_fetch[item]]):
                        category_id = pending_fetch.pop(future)
                        try:
                            rows = future.result()
                            fetched(category_id, rows)
                            pending_epg[epg_executor.submit(enrich_category, category_id, rows)] = category_id
                            consecutive_failures = 0
                        except XtreamError as exc:
                            if category_id not in retried:
                                retry_categories.append(category_id)
                                if progress_reporter:
                                    progress_reporter("xtream_category_update", category_id=category_id,
                                                      status="queued", detail="Retrying after other categories")
                            else:
                                failed_fetch(category_id, exc)
                            consecutive_failures += 1
                        if consecutive_failures >= CATEGORY_FAILURE_BACKOFF_AFTER and remaining_categories:
                            backoff_pending = True
                            print(f"Xtream category fetch backing off {CATEGORY_FAILURE_BACKOFF_SECONDS}s "
                                  f"after {consecutive_failures} consecutive failures", flush=True)
                            consecutive_failures = 0
                        submit_next()
                    for future in sorted(done & pending_epg.keys(),
                                         key=lambda item: selected_order[pending_epg[item]]):
                        category_id = pending_epg.pop(future)
                        ready(category_id, future.result())
                    if not pending_fetch and not remaining_categories and retry_categories:
                        # A transient provider stall may clear while later
                        # categories are fetched. Retry once at the tail,
                        # rather than immediately hammering the same endpoint.
                        time.sleep(CATEGORY_FAILURE_BACKOFF_SECONDS)
                        for _ in range(min(fetch_workers, len(retry_categories))):
                            category_id = retry_categories.pop(0)
                            retried.add(category_id)
                            started_fetch(category_id)
                            pending_fetch[fetch_executor.submit(fetch_with_worker, category_id)] = category_id
                    if backoff_pending and not pending_fetch and not pending_epg:
                        # Complete every ready category before provider pacing
                        # pauses the next fetch submission.
                        time.sleep(CATEGORY_FAILURE_BACKOFF_SECONDS)
                        backoff_pending = False
                        for _ in range(fetch_workers - len(pending_fetch)):
                            submit_next()
        finally:
            epg_client.session.close()
    else:
        retry_categories = []
        for category_id in available_selected:
            started_fetch(category_id)
            try:
                rows = client.get_live_streams(category_id)
                fetched(category_id, rows)
                _enrich_streams_with_epg(client, {category_id: rows},
                                         progress_callback=report_epg,
                                         epg_cache=epg_cache, provider_state=epg_state)
                ready(category_id, rows)
                consecutive_failures = 0
            except XtreamError as exc:
                retry_categories.append(category_id)
                if progress_reporter:
                    progress_reporter("xtream_category_update", category_id=category_id,
                                      status="queued", detail="Retrying after other categories")
                consecutive_failures += 1
                if consecutive_failures >= CATEGORY_FAILURE_BACKOFF_AFTER and len(streams) + len(failed) < len(available_selected):
                    back_off_if_needed()
        if retry_categories:
            time.sleep(CATEGORY_FAILURE_BACKOFF_SECONDS)
        for category_id in retry_categories:
            started_fetch(category_id)
            try:
                rows = client.get_live_streams(category_id)
                fetched(category_id, rows)
                _enrich_streams_with_epg(client, {category_id: rows},
                                         progress_callback=report_epg,
                                         epg_cache=epg_cache, provider_state=epg_state)
                ready(category_id, rows)
            except XtreamError as exc:
                failed_fetch(category_id, exc)
    if not streams:
        raise XtreamError("Could not fetch any currently available configured Xtream categories")
    # Reconciliation and diagnostics retain configured order, even when network
    # requests complete in a different order.
    streams = {category_id: streams[category_id] for category_id in available_selected if category_id in streams}
    if diagnostics is not None:
        diagnostics.update({
            "missing_category_ids": missing,
            "failed_category_ids": [category_id for category_id in available_selected if category_id in failed],
            "fetched_category_ids": list(streams),
        })
    return categories, streams


def run(db_path: Path, environ: Optional[Mapping[str, str]] = None,
        client_factory=XtreamClient, canonical_ai_mode: str = "disabled",
        ai_budget_state_path: Optional[Path] = None) -> dict[str, Any]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    client = None
    try:
        from xtream_pool import XtreamPool
        from xtream_epg import refresh_epg
        pool = XtreamPool(db_path, environ, client_factory=client_factory)
        pool_status = pool.check_accounts()
        metadata_configs = load_metadata_configs(conn, environ)
        config = metadata_configs[0]
        config.validate(require_categories=False)
        client = client_factory(config)
        client.metadata_configs = metadata_configs
        client.request_gate = AccountGate(db_path)
        from xtream_accounts import safe_value
        from server.services.xtream_persistent import list_channels, reconcile_channels
        from sports_metadata import ensure_schema as ensure_sports_schema, sync_legacy_events
        from local_ai_event_parser import load_config as load_ai_config
        ensure_schema(conn)
        ensure_sports_schema(conn)
        conn.execute("PRAGMA busy_timeout=30000")
        ai_budget = ([load_ai_config(conn).max_requests_per_refresh]
                     if canonical_ai_mode == "bounded" else None)
        deterministic_executor = ThreadPoolExecutor(max_workers=1)
        ai_executor = (ThreadPoolExecutor(max_workers=1)
                       if canonical_ai_mode != "disabled" else None)
        deterministic_futures = []
        ai_futures = []
        resolution_started = False
        resolution_lock = threading.Lock()
        metric_keys = ("records", "completed", "resolved", "skipped", "reused_existing",
                       "eligible", "cache_hits", "requests", "valid", "failures", "timeouts",
                       "transport_failures", "validation_failures", "budget_exhausted",
                       "resolved_without_ai", "ai_interpretations_used", "pending_local_ai")
        resolution_totals = {"deterministic": {key: 0 for key in metric_keys},
                             "ai": {key: 0 for key in metric_keys}}

        def report_resolution(kind: str, **fields: Any) -> None:
            with resolution_lock:
                cumulative = {key: resolution_totals[kind][key] + int(fields.get(key) or 0)
                              for key in metric_keys}
                emit_progress("event_resolution_pass", pass_name=kind,
                              status="running", ai_mode=canonical_ai_mode, **cumulative)

        def finish_resolution_category(pass_name: str, summary: Mapping[str, Any]) -> None:
            with resolution_lock:
                for key in metric_keys:
                    resolution_totals[pass_name][key] += int(summary.get(key) or 0)
                emit_progress("event_resolution_pass", pass_name=pass_name,
                              status="running", ai_mode=canonical_ai_mode,
                              **resolution_totals[pass_name])

        def resolve_ai(event_ids: set[str]) -> None:
            with closing(sqlite3.connect(str(db_path), timeout=30)) as ai_conn:
                ai_conn.execute("PRAGMA busy_timeout=30000")
                summary = sync_legacy_events(
                    ai_conn, ai_mode=canonical_ai_mode, _pass="ai", event_ids=event_ids,
                    ai_budget_override=ai_budget, commit_each=True, schema_ready=True,
                    progress_callback=lambda **fields: report_resolution("ai", **fields),
                )
                finish_resolution_category("ai", summary)

        def resolve_deterministic(event_ids: set[str]) -> None:
            with closing(sqlite3.connect(str(db_path), timeout=30)) as resolution_conn:
                resolution_conn.execute("PRAGMA busy_timeout=30000")
                summary = sync_legacy_events(
                    resolution_conn, ai_mode="disabled", _pass="deterministic",
                    event_ids=event_ids, commit_each=True, schema_ready=True,
                    progress_callback=lambda **fields: report_resolution("deterministic", **fields),
                )
                finish_resolution_category("deterministic", summary)
            if ai_executor:
                ai_futures.append(ai_executor.submit(resolve_ai, event_ids))
        snapshot_diagnostics: dict[str, Any] = {}
        result: dict[str, Any] = {
            "observed_upstream": 0, "normalized": 0, "imported": 0,
            "skipped_placeholder": 0, "skipped_unparseable": 0,
            "stale_removed": 0, "category_results": [],
        }
        imported_at = datetime.now(timezone.utc)

        def import_ready(category_id: str, category_name: str, rows: list[dict]) -> None:
            nonlocal resolution_started
            clean_rows = safe_value(rows, pool.accounts)
            chunk = ingest_payload(
                conn, [{"category_id": category_id, "category_name": category_name}],
                {category_id: clean_rows}, config, now=imported_at,
                reconciled_category_ids=(category_id,), reconcile_persistent=False,
                progress_callback=lambda cid, status, **fields: emit_progress(
                    "xtream_category_update", category_id=cid, status=status, **fields
                ),
            )
            for key in ("observed_upstream", "normalized", "imported", "skipped_placeholder",
                        "skipped_unparseable", "stale_removed"):
                result[key] += chunk[key]
            result["category_results"].extend(chunk["category_results"])
            for category in chunk["category_results"]:
                emit_progress("xtream_category_update", **category, status="complete",
                              finished_at=datetime.now(timezone.utc).isoformat(), detail="Imported")

            if not resolution_started:
                resolution_started = True
                emit_progress("event_resolution_start", ai_mode=canonical_ai_mode,
                              started_at=datetime.now(timezone.utc).isoformat())
            event_ids = set(chunk["event_ids"])
            if event_ids:
                deterministic_futures.append(deterministic_executor.submit(
                    resolve_deterministic, event_ids,
                ))

        try:
            try:
                categories, streams = (fetch_snapshot(client, config, snapshot_diagnostics,
                                                      progress_reporter=emit_progress,
                                                      on_category_ready=import_ready)
                                       if config.category_ids else ([], {}))
            except XtreamError as exc:
                # A failing dynamic category must not suppress a healthy static
                # guide. Preserve old events and log the credential-free cause.
                detail = safe_value(str(exc), pool.accounts)
                print(f"Xtream dynamic category refresh failed: {detail}; previous events preserved", flush=True)
                categories, streams = [], {}
                snapshot_diagnostics.update(fetched_category_ids=[], failed_category_ids=list(config.category_ids),
                                            dynamic_error=detail)
        finally:
            deterministic_executor.shutdown(wait=True)
            if ai_executor:
                ai_executor.shutdown(wait=True)
            resolution_failed = False
            for future in deterministic_futures:
                try:
                    future.result()
                except Exception as exc:
                    resolution_failed = True
                    print(f"Xtream early deterministic resolution deferred: {type(exc).__name__}", flush=True)
            ai_failed = False
            for future in ai_futures:
                try:
                    future.result()
                except Exception as exc:
                    ai_failed = True
                    print(f"Xtream early AI resolution deferred: {type(exc).__name__}", flush=True)
            if resolution_started:
                emit_progress("event_resolution_pass", pass_name="deterministic",
                              status="failed" if resolution_failed else "complete",
                              ai_mode=canonical_ai_mode,
                              **resolution_totals["deterministic"])
                if canonical_ai_mode == "disabled":
                    emit_progress("event_resolution_pass", pass_name="ai", status="disabled",
                                  ai_mode=canonical_ai_mode, **resolution_totals["ai"])
                else:
                    emit_progress("event_resolution_pass", pass_name="ai",
                                  status="failed" if ai_failed else "complete",
                                  ai_mode=canonical_ai_mode, **resolution_totals["ai"])
                emit_progress("event_resolution_done", status="failed" if ai_failed or resolution_failed else "complete",
                              ai_mode=canonical_ai_mode,
                              finished_at=datetime.now(timezone.utc).isoformat())
            if ai_budget_state_path and ai_budget is not None:
                ai_budget_state_path.write_text(json.dumps({"remaining": ai_budget[0]}), encoding="utf-8")
        categories, streams = safe_value(categories, pool.accounts), safe_value(streams, pool.accounts)
        selected_order = {category_id: index for index, category_id in enumerate(config.category_ids)}
        result["category_results"].sort(key=lambda row: selected_order[row["category_id"]])
        category_names = {str(item["category_id"]): str(item.get("category_name") or "Xtream")
                          for item in categories if item.get("category_id") is not None}
        result.update(reconcile_channels(conn, streams, category_names))
        result.update(snapshot_diagnostics)
        # Persistent channels can belong to categories deliberately excluded
        # from dynamic event ingestion. Reconcile only those configured static
        # categories, never the full provider catalogue or failed snapshots.
        static_categories = {c["category_id"] for c in list_channels(conn, enabled_only=True)} - set(streams)
        static_snapshot = {}
        for category_id in sorted(static_categories):
            try:
                static_snapshot[category_id] = safe_value(client.get_live_streams(category_id), pool.accounts)
            except XtreamError:
                continue
        if static_snapshot:
            result["persistent_extra_categories"] = reconcile_channels(conn, static_snapshot)
        result["provider_capacity_discovered"] = pool_status["capacity"]
        result["persistent_epg"] = refresh_epg(conn, client, pool.accounts)
        return result
    finally:
        if client is not None and hasattr(client, "session"):
            try:
                client.session.close()
            except Exception:
                pass
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ingest configured Xtream live categories")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--canonical-ai-mode", choices=("disabled", "bounded", "unlimited"),
                        default="disabled")
    parser.add_argument("--ai-budget-state", type=Path)
    args = parser.parse_args(argv)
    try:
        result = run(args.db, canonical_ai_mode=args.canonical_ai_mode,
                     ai_budget_state_path=args.ai_budget_state)
    except XtreamError as exc:
        # XtreamError messages are deliberately credential-free.
        print(f"Xtream ingest failed: {exc}")
        return 1
    if result.get("missing_category_ids"):
        print(
            "Xtream ingest warning: configured categories not returned; "
            "prior rows preserved: " + ", ".join(result["missing_category_ids"])
        )
    if result.get("failed_category_ids"):
        print(
            "Xtream ingest warning: category requests failed; "
            "prior rows preserved: " + ", ".join(result["failed_category_ids"])
        )
    for item in result.get("persistent_reconciliations", []):
        print(
            "Xtream persistent channel reconciled: "
            f"id={item['id']} stream_id={item['old_stream_id']}->{item['new_stream_id']}"
        )
    print(
        "Xtream ingest complete: "
        f"observed_upstream={result['observed_upstream']} "
        f"normalized={result['normalized']} "
        f"imported={result['imported']} "
        f"skipped_placeholder={result['skipped_placeholder']} "
        f"skipped_unparseable={result['skipped_unparseable']} "
        f"stale_removed={result['stale_removed']} "
        f"persistent_configured={result['persistent_configured']} "
        f"persistent_available={result['persistent_available']} "
        f"persistent_reconciled={result['persistent_reconciled']} "
        f"persistent_unavailable={result['persistent_unavailable']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
