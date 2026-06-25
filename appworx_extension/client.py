"""Thin HTTP client for the AppWorx REST API.

Auth flow observed in the workflows:
  POST {base_url}/auth   -- Basic auth, body is the bearer token (plain text)
  GET  {base_url}/api/jobs                                    Authorization: Bearer <token>
  GET  {base_url}/api/process-flows                           Authorization: Bearer <token>
  GET  {base_url}/api/tasks/history?size=N&taskStatus=...     Authorization: Bearer <token>
  GET  {base_url}/api/tasks/backlog?size=N                    Authorization: Bearer <token>
  GET  {base_url}/auth/api/summary/agents/master              Authorization: Bearer <token>
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests
from requests.auth import HTTPBasicAuth

logger = logging.getLogger(__name__)


@dataclass
class AppWorxConfig:
    display_name: str
    base_url: str
    username: str
    password: str
    verify_tls: bool = True
    request_timeout: int = 30
    history_page_size: int = 200
    history_path: str = "/api/tasks/history"
    backlog_path: str = "/api/tasks/backlog"
    agent_path: str = "/api/summary/agents/master"
    history_finished_status: str = "Finished"
    history_failed_status: str = "INACTIVE"

    @property
    def host(self) -> str:
        # Strip scheme + port for use as a dimension.
        raw = self.base_url.split("://", 1)[-1]
        return raw.split("/", 1)[0].split(":", 1)[0]


class AppWorxError(RuntimeError):
    pass


class AppWorxClient:
    """Bearer-token client with lazy re-auth on 401."""

    def __init__(self, cfg: AppWorxConfig):
        self.cfg = cfg
        self._token: Optional[str] = None
        self._token_acquired_at: float = 0.0
        self._session = requests.Session()

    # ---- auth ----

    def _authenticate(self) -> str:
        url = f"{self.cfg.base_url.rstrip('/')}/auth"
        resp = self._session.post(
            url,
            auth=HTTPBasicAuth(self.cfg.username, self.cfg.password),
            verify=self.cfg.verify_tls,
            timeout=self.cfg.request_timeout,
        )
        if resp.status_code >= 400:
            raise AppWorxError(
                f"auth POST {url} returned {resp.status_code}: {resp.text[:200]}"
            )
        token = resp.text.strip()
        if not token:
            raise AppWorxError(f"auth POST {url} returned an empty body")
        self._token = token
        self._token_acquired_at = time.time()
        return token

    def _auth_header(self) -> dict[str, str]:
        if self._token is None:
            self._authenticate()
        return {"Authorization": f"Bearer {self._token}"}

    # ---- generic GET with one re-auth retry ----

    def _get_json(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        url = f"{self.cfg.base_url.rstrip('/')}{path}"
        for attempt in (1, 2):
            resp = self._session.get(
                url,
                headers=self._auth_header(),
                params=params,
                verify=self.cfg.verify_tls,
                timeout=self.cfg.request_timeout,
            )
            if resp.status_code == 401 and attempt == 1:
                logger.info("Token rejected at %s, re-authenticating", url)
                self._token = None
                continue
            if resp.status_code >= 400:
                raise AppWorxError(
                    f"GET {url} returned {resp.status_code}: {resp.text[:200]}"
                )
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype or resp.text.startswith(("[", "{")):
                return resp.json()
            return resp.text
        # unreachable
        raise AppWorxError(f"GET {url} failed after retry")

    # ---- endpoint wrappers ----

    def jobs(self) -> list[dict[str, Any]]:
        return self._get_json("/api/jobs") or []

    def process_flows(self) -> list[dict[str, Any]]:
        return self._get_json("/api/process-flows") or []

    def history_finished(self) -> list[dict[str, Any]]:
        return (
            self._get_json(
                self.cfg.history_path,
                params={
                    "size": self.cfg.history_page_size,
                    "taskStatus": self.cfg.history_finished_status,
                },
            )
            or []
        )

    def history_failed(self) -> list[dict[str, Any]]:
        return (
            self._get_json(
                self.cfg.history_path,
                params={
                    "size": self.cfg.history_page_size,
                    "taskStatus": self.cfg.history_failed_status,
                },
            )
            or []
        )

    def backlog(self) -> list[dict[str, Any]]:
        return (
            self._get_json(
                self.cfg.backlog_path,
                params={"size": self.cfg.history_page_size},
            )
            or []
        )

    def agent_master(self) -> dict[str, Any]:
        return self._get_json(self.cfg.agent_path) or {}
