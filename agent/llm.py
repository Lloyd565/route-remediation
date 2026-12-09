"""Model-agnostic, rate-limited chat client for Groq's OpenAI-compatible API.

This is the only module that talks to the network. Everything is injectable
(`create`, `clock`, `sleep`) so the agent is testable offline.

Free tier for openai/gpt-oss-20b: 30 RPM / 8K TPM. We stay under 25 RPM / 7K TPM so
a burst never hits a 429 in the first place; 429s that still happen (shared quota,
clock skew) honor `retry-after`, then fall back to exponential backoff + jitter.
"""
import collections
import json
import os
import random
import time

import openai
from dotenv import load_dotenv

GROQ_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-20b"
LOCAL_URL = "http://localhost:11434/v1"  # Ollama's OpenAI-compatible API (Phase 6)
LOCAL_MODEL = "qwen2.5:3b"
MAX_TOKENS = 1024  # one routing decision; gpt-oss reasoning tokens count here too
WINDOW_S = 60.0
# A daily-limit retry-after can be hours: sleeping that long would freeze the loop
# thread past the end of an experiment run.
RETRY_AFTER_CAP_S = 60.0


class LLMError(RuntimeError):
    pass


def estimate_tokens(messages, tools, max_tokens):
    # ~4 chars/token, plus the full completion budget: Groq counts completion tokens
    # against TPM, so reserving max_tokens up front is the conservative side.
    return len(json.dumps(messages) + json.dumps(tools)) // 4 + max_tokens


class RateLimiter:
    """Two sliding 60s windows: requests AND tokens. acquire() blocks until both fit."""

    def __init__(self, rpm=25, tpm=7000, clock=time.monotonic, sleep=time.sleep):
        self.rpm, self.tpm, self.clock, self.sleep = rpm, tpm, clock, sleep
        self._req = collections.deque()  # request timestamps
        self._tok = collections.deque()  # [timestamp, tokens] (list: settle() edits it)

    def _purge(self, now):
        for q in (self._req, self._tok):
            while q and (q[0] if q is self._req else q[0][0]) <= now - WINDOW_S:
                q.popleft()

    def acquire(self, est_tokens):
        while True:
            now = self.clock()
            self._purge(now)
            used = sum(n for _, n in self._tok)
            # An estimate above the whole budget can never "fit"; admit it alone on an
            # empty window instead of deadlocking.
            tok_ok = used + est_tokens <= self.tpm or not self._tok
            if len(self._req) < self.rpm and tok_ok:
                self._req.append(now)
                self._tok.append([now, est_tokens])
                return
            oldest = self._req[0] if len(self._req) >= self.rpm else self._tok[0][0]
            self.sleep(max(oldest + WINDOW_S - now, 0.01))

    def settle(self, est_tokens, actual_tokens):
        """Swap the newest matching reservation for the real usage."""
        for entry in reversed(self._tok):
            if entry[1] == est_tokens:
                entry[1] = actual_tokens
                return


class LLMClient:
    def __init__(self, model=None, api_key=None, base_url=GROQ_URL, limiter=None,
                 max_retries=5, create=None, sleep=time.sleep, timeout=30,
                 reasoning_effort="medium"):
        self._secret = api_key or ""
        self.base_url = base_url
        # A gpt-oss knob: None omits it (Ollama's qwen2.5 answers 400 when it is sent).
        self.reasoning_effort = reasoning_effort
        if create is None:
            load_dotenv()
            self._secret = api_key or os.environ.get("GROQ_API_KEY", "")
            if not self._secret:
                raise LLMError("GROQ_API_KEY not set (copy .env.example to .env)")
            # max_retries=0: the SDK's own retries would bypass our limiter and our
            # accounting of requests per episode.
            create = openai.OpenAI(api_key=self._secret, base_url=base_url, max_retries=0,
                                   timeout=timeout).chat.completions.create
        self.model = model or os.environ.get("LLM_MODEL", DEFAULT_MODEL)
        self.limiter = limiter or RateLimiter()
        self.max_retries, self.create, self.sleep = max_retries, create, sleep
        # One entry per HTTP attempt (Phase 7 telemetry); the experiment runner drains it.
        self.calls = []

    def _redact(self, text):
        return text.replace(self._secret, "***") if self._secret else text

    @staticmethod
    def _backoff(attempt):
        return min(30, 2 ** attempt) + random.uniform(0, 1)

    def chat(self, messages, tools, tool_choice="auto"):
        """One completion. Returns (assistant message dict, usage dict)."""
        # "medium", not "low": at low effort zero-shot copied r2's baseline lp 100
        # (5/5 rejected); medium chose a winning lp (3/3). Same for both modes so the
        # mode comparison stays fair.
        kw = {"model": self.model, "messages": messages, "temperature": 0,
              "max_completion_tokens": MAX_TOKENS}
        if self.reasoning_effort:
            kw["reasoning_effort"] = self.reasoning_effort
        if tools:
            kw.update(tools=tools, tool_choice=tool_choice)
        est = estimate_tokens(messages, tools, MAX_TOKENS)
        last = ""
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire(est)
            t0 = time.time()
            call = {"t": t0, "latency_s": None, "status": "error",
                    "prompt_tokens": None, "completion_tokens": None}
            self.calls.append(call)
            try:
                r = self.create(**kw)
            except openai.RateLimitError as e:
                call.update(latency_s=time.time() - t0, status="429")
                self.limiter.settle(est, 0)  # the request counted, its tokens did not
                # Groq names the exhausted limit; a per-day one won't clear within a run,
                # so retrying only blinds the loop. The runner reads this prefix.
                if "per day" in str(e).lower():
                    raise LLMError(self._redact(f"daily quota: {e}"[:300])) from None
                delay = min(self._retry_after(e) or self._backoff(attempt), RETRY_AFTER_CAP_S)
                last = "HTTP 429"
            except openai.APIStatusError as e:
                call.update(latency_s=time.time() - t0, status=f"http {e.status_code}")
                self.limiter.settle(est, 0)
                if e.status_code < 500:  # 400 tool_use_failed, 401, 404...: not transient
                    raise LLMError(self._redact(f"HTTP {e.status_code}: {e.message}"[:300])) from None
                delay, last = self._backoff(attempt), f"HTTP {e.status_code}"
            except openai.APIConnectionError as e:  # includes APITimeoutError
                call["latency_s"] = time.time() - t0
                self.limiter.settle(est, 0)
                delay, last = self._backoff(attempt), type(e).__name__
            except openai.APIError as e:  # e.g. APIResponseValidationError: not transient
                raise LLMError(self._redact(f"{type(e).__name__}: {e.message}"[:300])) from None
            else:
                try:
                    u = r.usage
                    usage = {"prompt_tokens": u.prompt_tokens,
                             "completion_tokens": u.completion_tokens,
                             "total_tokens": u.total_tokens}
                    msg = self._normalize(r.choices[0].message)
                except (AttributeError, IndexError, TypeError) as e:
                    # A 200 with no usage/choices must surface as LLMError, not kill the loop.
                    raise LLMError(f"malformed response: {type(e).__name__}") from None
                self.limiter.settle(est, usage["total_tokens"])
                call.update(latency_s=time.time() - t0, status="ok",
                            prompt_tokens=usage["prompt_tokens"],
                            completion_tokens=usage["completion_tokens"])
                return msg, usage
            if attempt < self.max_retries:
                self.sleep(delay)
        raise LLMError(f"gave up after {self.max_retries} retries: {last}")

    @staticmethod
    def _retry_after(e):
        try:
            return float(e.response.headers.get("retry-after"))
        except (TypeError, ValueError):  # absent, or an HTTP-date we don't parse
            return None

    @staticmethod
    def _normalize(m):
        # Only role/content/tool_calls go back into the conversation: gpt-oss adds
        # fields like `reasoning` that Groq may reject when re-sent.
        out = {"role": "assistant", "content": m.content}
        if m.tool_calls:
            out["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.function.name,
                                               "arguments": c.function.arguments}}
                                 for c in m.tool_calls]
        return out


def make_llm(backend="groq"):
    """LLMClient for a backend: "groq" (cloud, rate-limited) or "local" (Ollama SLM).

    Only the client differs; Agent, tools and the remediation pipeline are shared, so
    Phase 7 compares who decides, not how decisions are executed.
    """
    load_dotenv()  # the local overrides below may live in .env (LLMClient loads it too late)
    if backend == "groq":
        return LLMClient()
    if backend == "local":
        return LLMClient(model=os.environ.get("LOCAL_LLM_MODEL", LOCAL_MODEL),
                         # Ollama ignores the key, the SDK requires one. Not "local": _redact would
                         # turn "localhost" in error messages into "***host".
                         api_key="sk-unused-by-ollama",
                         base_url=os.environ.get("LOCAL_LLM_URL", LOCAL_URL),
                         # No quota locally: a limiter that never blocks.
                         limiter=RateLimiter(rpm=10**6, tpm=10**9),
                         # CPU inference: ~2s warm, ~9s cold (model load) per request.
                         timeout=120, reasoning_effort=None,
                         # No quota to back off from, and a timed-out CPU generation may
                         # still occupy the server: 5 retries x 120s would leave the loop
                         # blind for ~12 min. One retry caps it at ~4 min.
                         max_retries=1)
    raise ValueError(f"unknown LLM backend {backend!r}")
