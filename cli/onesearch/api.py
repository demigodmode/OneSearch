# Copyright (C) 2025 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""API client wrapper for OneSearch backend."""

from typing import Any
from urllib.parse import urljoin

import requests


class APIError(Exception):
    """Exception raised for API errors."""

    def __init__(self, message: str, status_code: int | None = None, details: Any = None):
        self.message = message
        self.status_code = status_code
        self.details = details
        super().__init__(self.message)


class OneSearchAPI:
    """Client for the OneSearch backend API."""

    def __init__(self, base_url: str = "http://localhost:8000", timeout: int = 30, token: str | None = None):
        """Initialize the API client.

        Args:
            base_url: Backend API base URL.
            timeout: Request timeout in seconds.
            token: Optional bearer token.
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        if token:
            self.session.headers.update({"Authorization": f"Bearer {token}"})

    def _url(self, endpoint: str) -> str:
        """Build full URL for an endpoint."""
        return urljoin(self.base_url + "/", endpoint.lstrip("/"))

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict | None = None,
        json: dict | None = None,
        allow_status_codes: set[int] | None = None,
    ) -> Any:
        """Make an API request.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE).
            endpoint: API endpoint path.
            params: Query parameters.
            json: JSON body data.

        Returns:
            Response JSON data.

        Raises:
            APIError: If the request fails.
        """
        url = self._url(endpoint)
        try:
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=json,
                timeout=self.timeout,
            )
            if allow_status_codes and response.status_code in allow_status_codes:
                if response.content:
                    return response.json()
                return None

            response.raise_for_status()
            if response.content:
                return response.json()
            return None
        except requests.exceptions.ConnectionError as err:
            raise APIError(
                f"Could not connect to OneSearch at {self.base_url}. "
                "Is the server running?"
            ) from err
        except requests.exceptions.Timeout as err:
            raise APIError(f"Request to {url} timed out after {self.timeout}s") from err
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code
            try:
                details = e.response.json()
                message = details.get("detail", str(e))
            except Exception:
                details = None
                message = str(e)

            if status_code in (401, 403):
                message = f"{message}. Run 'onesearch login' or set ONESEARCH_TOKEN."

            raise APIError(message, status_code=status_code, details=details) from e

    def login(self, username: str, password: str) -> dict:
        """Authenticate and return token payload."""
        return self._request(
            "POST",
            "/api/auth/login",
            json={"username": username, "password": password},
        )

    def logout(self) -> dict:
        """Logout current user."""
        return self._request("POST", "/api/auth/logout")

    def whoami(self) -> dict:
        """Return current user info."""
        return self._request("GET", "/api/auth/me")

    def auth_status(self) -> dict:
        """Return auth setup status."""
        return self._request("GET", "/api/auth/status")

    # Health endpoints
    def health(self, allow_degraded: bool = False) -> dict:
        """Check system health."""
        allowed = {503} if allow_degraded else None
        return self._request("GET", "/api/health", allow_status_codes=allowed)

    def status(self) -> dict:
        """Get system status."""
        return self._request("GET", "/api/status")

    def source_status(self, source_id: str) -> dict:
        """Get status for a specific source."""
        return self._request("GET", f"/api/status/{source_id}")

    # Source endpoints
    def list_sources(self) -> list[dict]:
        """List all sources."""
        return self._request("GET", "/api/sources")

    def get_source(self, source_id: str) -> dict:
        """Get a specific source."""
        return self._request("GET", f"/api/sources/{source_id}")

    def create_source(
        self,
        name: str,
        root_path: str,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ) -> dict:
        """Create a new source.

        Args:
            name: Source display name.
            root_path: Root path to index.
            include_patterns: List of glob patterns to include.
            exclude_patterns: List of glob patterns to exclude.

        Returns:
            Created source data.
        """
        data = {
            "name": name,
            "root_path": root_path,
        }
        if include_patterns:
            data["include_patterns"] = include_patterns
        if exclude_patterns:
            data["exclude_patterns"] = exclude_patterns
        return self._request("POST", "/api/sources", json=data)

    def update_source(
        self,
        source_id: str,
        name: str | None = None,
        include_patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ) -> dict:
        """Update a source.

        Args:
            source_id: Source ID.
            name: New source name.
            include_patterns: New include patterns (list of globs).
            exclude_patterns: New exclude patterns (list of globs).

        Returns:
            Updated source data.
        """
        data = {}
        if name is not None:
            data["name"] = name
        if include_patterns is not None:
            data["include_patterns"] = include_patterns
        if exclude_patterns is not None:
            data["exclude_patterns"] = exclude_patterns
        return self._request("PUT", f"/api/sources/{source_id}", json=data)

    def delete_source(self, source_id: str) -> None:
        """Delete a source."""
        self._request("DELETE", f"/api/sources/{source_id}")

    def reindex_source(self, source_id: str, full: bool = False) -> dict:
        """Trigger reindex for a source.

        Args:
            source_id: Source ID.
            full: If true, clear metadata and rebuild every file from scratch.

        Returns:
            The backend's acknowledgement. The reindex runs in the background,
            so this has no final statistics.
        """
        suffix = "?full=true" if full else ""
        return self._request("POST", f"/api/sources/{source_id}/reindex{suffix}")

    # Search endpoints
    def search(
        self,
        query: str,
        source_id: str | None = None,
        file_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        """Search indexed documents.

        Args:
            query: Search query string.
            source_id: Filter by source ID.
            file_type: Filter by file type (text, markdown, pdf).
            limit: Maximum results to return.
            offset: Result offset for pagination.

        Returns:
            Search results with metadata.
        """
        data: dict = {
            "q": query,
            "limit": limit,
            "offset": offset,
        }
        if source_id is not None:
            data["source_id"] = source_id
        if file_type is not None:
            data["type"] = file_type
        return self._request("POST", "/api/search", json=data)
