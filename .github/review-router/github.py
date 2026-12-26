"""GitHub's REST and GraphQL APIs over urllib. The token never leaves the header."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from typing import Any, Protocol

API = "https://api.github.com"


class ApiError(Exception):
    pass


class Api(Protocol):
    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def get(self, path: str) -> Any: ...
    def post(self, path: str, body: dict[str, Any]) -> Any: ...
    def patch(self, path: str, body: dict[str, Any]) -> Any: ...
    def expires(self, path: str) -> str: ...


class Http:
    def __init__(self, token: str, base: str = API) -> None:
        self.token = token
        self.base = base
        self.ends = ""  # when the token ends, as the last answer said

    def _request(self, method: str, path: str, body: dict[str, Any] | None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "review-router")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                self.ends = resp.headers.get("github-authentication-token-expiration") or ""
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path.split('?')[0]}: HTTP {e.code}") from None
        except (urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError, OSError) as e:
            raise ApiError(f"{method} {path.split('?')[0]}: {type(e).__name__}") from None

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self._request("POST", "/graphql", {"query": query, "variables": variables or {}})
        if not isinstance(result, dict):
            raise ApiError("POST /graphql: not a JSON object")
        if result.get("errors"):
            parts = [f"{e.get('type', '')}: {e.get('message', '')}" for e in result["errors"] if isinstance(e, dict)]
            raise ApiError("POST /graphql: " + " ".join("; ".join(parts).split())[:300])
        if not isinstance(result.get("data"), dict):
            raise ApiError("POST /graphql: no data")
        return result["data"]

    def get(self, path: str) -> Any:
        return self._request("GET", path, None)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("POST", path, body)

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("PATCH", path, body)

    def expires(self, path: str) -> str:
        """When the token ends, in GitHub's words; "" for one that does not say."""
        self.get(path)
        return self.ends
