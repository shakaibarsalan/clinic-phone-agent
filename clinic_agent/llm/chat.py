"""Chat model client for any OpenAI-compatible endpoint, plus record and replay.

A cassette is a JSONL file of model replies keyed by a hash of the whole
request (messages, tools, tool choice, token limit). Tests and the evaluation
replay it, so they run offline and cost nothing. Change the prompt, a tool or
anything else the model sees and the hash changes: replay fails until the
replies are recorded again with a live model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

MAX_WAIT = 3.0  # seconds; someone is on the line, and a person is better than a longer silence


class ModelError(Exception):
    """The model did not give a usable answer. The call goes to a person."""

    def __init__(self, problem: str, body: str = ""):
        super().__init__(problem)
        self.body = body  # the provider's own words; kept out of the message because messages get logged


class CassetteMiss(Exception):
    """Not a ModelError on purpose: a stale recording must fail loudly, not look like an outage."""


@dataclass
class Reply:
    message: dict[str, Any]
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return (self.message.get("content") or "").strip()

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return self.message.get("tool_calls") or []


class ChatModel(Protocol):
    name: str

    async def reply(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *, tool_choice: Any = "auto",
                    max_tokens: int = 700) -> Reply: ...


class OpenAICompatible:
    def __init__(self, *, base_url: str, model: str, api_key: str, reasoning_effort: str | None = None,
                 timeout: float = 20.0, retries: int = 1, http: httpx.AsyncClient | None = None):
        self.name = model
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.effort = reasoning_effort
        self.timeout = timeout
        self.retries = retries  # a caller is waiting, so one quick retry by default
        self.http = http or httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"})

    async def reply(self, messages, tools, *, tool_choice="auto", max_tokens=700) -> Reply:
        body: dict[str, Any] = {"model": self.name, "messages": messages, "max_tokens": max_tokens}
        if tools:
            body |= {"tools": tools, "tool_choice": tool_choice}
        if self.effort:
            body["reasoning_effort"] = self.effort
        problem, detail = "", ""
        for attempt in range(self.retries + 1):
            wait = 0.4 * 2**attempt
            try:
                resp = await self.http.post(self.url, json=body, timeout=self.timeout)
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
            else:
                if resp.status_code == 200:
                    return self._parse(resp.json())
                problem, detail = f"HTTP {resp.status_code}", resp.text
                if resp.status_code not in (408, 409, 429) and resp.status_code < 500:
                    break
                wait = max(wait, float(resp.headers.get("retry-after") or 0))
            if wait > MAX_WAIT:
                break
            if attempt < self.retries:
                await asyncio.sleep(wait)
        raise ModelError(problem, detail)

    @staticmethod
    def _parse(data: dict[str, Any]) -> Reply:
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise ModelError("no choices in the reply") from exc
        # Keep only what has to go back on the next request. extra_content carries
        # provider data (Gemini's thought signatures) that must be returned as is.
        kept: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
        if message.get("tool_calls"):
            kept["tool_calls"] = [{k: c[k] for k in ("id", "type", "function", "extra_content") if k in c}
                                  for c in message["tool_calls"]]
        u = data.get("usage") or {}
        return Reply(kept, {"in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)})


def request_key(messages: list[dict[str, Any]], tools: list[dict[str, Any]], tool_choice: Any, max_tokens: int) -> str:
    blob = json.dumps([messages, tools, tool_choice, max_tokens], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def read_cassette(path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    meta: dict[str, Any] = {}
    rows: dict[str, dict[str, Any]] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if "meta" in row:
                meta = row["meta"]
            else:
                rows[row["key"]] = row
    return meta, rows


class Replay:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.meta, self.rows = read_cassette(self.path)
        if not self.rows:
            raise CassetteMiss(f"{self.path} is empty or missing")
        self.name = self.meta["model"]
        self.used: set[str] = set()

    async def reply(self, messages, tools, *, tool_choice="auto", max_tokens=700) -> Reply:
        key = request_key(messages, tools, tool_choice, max_tokens)
        if key not in self.rows:
            raise CassetteMiss(f"request {key} is not in {self.path.name}: the prompt, a tool or the call changed since recording")
        self.used.add(key)
        return Reply(self.rows[key]["message"], self.rows[key]["usage"])


class Record:
    """Ask the live model and append its reply; requests already recorded are not sent again."""

    def __init__(self, live: ChatModel, path: str | Path):
        self.live, self.path, self.name = live, Path(path), live.name
        self.meta, self.rows = read_cassette(self.path)
        self.used: set[str] = set()
        if not self.meta:
            self.meta = {"model": live.name, "recorded": f"{datetime.now(UTC):%Y-%m-%d}"}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"meta": self.meta}) + "\n")

    async def reply(self, messages, tools, *, tool_choice="auto", max_tokens=700) -> Reply:
        key = request_key(messages, tools, tool_choice, max_tokens)
        self.used.add(key)
        if key not in self.rows:
            got = await self.live.reply(messages, tools, tool_choice=tool_choice, max_tokens=max_tokens)
            self.rows[key] = {"key": key, "message": got.message, "usage": got.usage}
            with self.path.open("a") as fh:
                fh.write(json.dumps(self.rows[key], ensure_ascii=False) + "\n")
        return Reply(self.rows[key]["message"], self.rows[key]["usage"])

    def drop_unused(self) -> None:
        """Rewrite the file with only the replies this run needed."""
        self.rows = {k: v for k, v in self.rows.items() if k in self.used}
        lines = [{"meta": self.meta}, *self.rows.values()]
        self.path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in lines))
