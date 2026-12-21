"""A repository on GitHub with one pull request, faked below the HTTP client."""

import base64
import json
from datetime import UTC, datetime, timedelta

import httpx
import respx

from review_agent.github.client import RAW_CONTENT

HEAD = "b" * 40
CONFIG_URL = "/repos/a/w/contents/.ai-review.yml"


class FakeRepository:
    """A repository with a base commit, a pull request, and one check."""

    def __init__(self, router: respx.MockRouter, base_sha: str) -> None:
        """Register the routes; tests change the attributes to change the answers."""
        self.settings: bytes | None = None  # in the base commit
        self.files: dict[str, bytes] = {"src/a.py": b"x = 1\n"}  # added by the PR
        self.output: dict[str, str] = {}
        self.reads: list[str] = []
        self.fail_next_publish = False
        self.base_sha = base_sha
        self.head = HEAD  # change it to simulate a push
        self.is_private: bool | None = False  # None: GitHub does not say
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        router.post("/app/installations/77/access_tokens").respond(
            201, json={"token": "t", "expires_at": expires}
        )
        router.get("/repos/a/w/pulls/1").mock(side_effect=self._pull_request)
        router.get(f"/repos/a/w/commits/{HEAD}/check-runs").respond(json={"check_runs": []})
        router.post("/repos/a/w/check-runs").respond(201, json={"id": 5})
        router.patch("/repos/a/w/check-runs/5").mock(side_effect=self._publish)
        router.get(CONFIG_URL).mock(side_effect=self._settings)
        router.get(f"/repos/a/w/compare/{base_sha}...{HEAD}").mock(side_effect=self._compare)
        router.get(url__regex=r".*/git/blobs/(?P<sha>\w+)$").mock(side_effect=self._blob)

    def _pull_request(self, _request: httpx.Request) -> httpx.Response:
        repo = {} if self.is_private is None else {"private": self.is_private}
        pr = {
            "state": "open",
            "head": {"sha": self.head},
            "base": {"repo": repo},
            "updated_at": "2100-01-01T00:00:00Z",
        }
        return httpx.Response(200, json=pr)

    def _settings(self, request: httpx.Request) -> httpx.Response:
        self.reads.append("settings")
        # Only the base commit has the file these tests expect; the head must not be asked.
        assert request.url.params["ref"] == self.base_sha
        if self.settings is None:
            return httpx.Response(404)
        return httpx.Response(200, content=self.settings, headers={"content-type": RAW_CONTENT})

    def _compare(self, _request: httpx.Request) -> httpx.Response:
        self.reads.append("compare")
        files = []
        for path, content in self.files.items():
            lines = content.decode().splitlines()
            patch = "\n".join([f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)])
            sha = base64.b16encode(path.encode()).decode()
            files.append({"filename": path, "status": "added", "sha": sha, "patch": patch})
        return httpx.Response(200, json={"files": files})

    def _blob(self, _request: httpx.Request, sha: str) -> httpx.Response:
        path = base64.b16decode(sha).decode()
        self.reads.append(path)
        if "submodule" in path:
            return httpx.Response(404)
        return httpx.Response(200, content=self.files[path], headers={"content-type": RAW_CONTENT})

    def _publish(self, request: httpx.Request) -> httpx.Response:
        if self.fail_next_publish:
            self.fail_next_publish = False
            return httpx.Response(422)
        body = json.loads(request.content)
        assert body["conclusion"] == "neutral"
        self.output = body["output"]
        return httpx.Response(200, json={})
