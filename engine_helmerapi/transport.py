"""HTTP transport: one JSON client, one downloader, one error vocabulary.

Every wire call the Engine makes goes through this module, so retry hints, the
provider's error envelope and error classification live in one place.

Standard library only: the skeleton carries no third-party runtime dependency,
so a new engine can be adopted without adding a package to the fleet.
"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from urllib.parse import urlencode, urljoin, urlsplit

DEFAULT_BASE_URL = "https://pay.helmer.sh/v1"
DEFAULT_TIMEOUT = 600.0
DOWNLOAD_TIMEOUT = 300.0
RETRY_AFTER_CAP = 300.0
USER_AGENT = "engine-helmerapi/0.1"

_MAX_ERROR_CHARS = 600

#: HTTP statuses and provider codes where every remaining input fails the same
#: way: the key is bad, a cap is reached, or the account is not allowed to run
#: models at all.
FATAL_STATUSES = frozenset({401, 403})
FATAL_TOKENS = (
    "insufficient",
    "payment",
    "billing",
    "balance",
    "quota",
    "unauthorized",
    "forbidden",
    "not allowed",
)

#: Transient: waiting and trying again is the documented advice.
RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRYABLE_TOKENS = ("rate limit", "ratelimit", "throttl", "too many", "high demand",
                    "temporarily unavailable", "timeout", "timed out")

#: The gateway's error codes (contracts v0.3 §3) as the engine's own sentence
#: and what the person can do: skip the file, wait, retry later, or stop.
SAYS = {
    "insufficient_credits": (
        "You are out of Helmer credits: your balance is {balance}. Top up with Buy credits; "
        "this file was skipped and the run goes on.", "skip"),
    "generations_off": ("Helmer generations are coming soon; they are not open yet.", "stop"),
    "scope_missing": ("This Helmer key is not switched on for generations yet.", "stop"),
    "frozen": ("Your Helmer account is frozen, so it cannot run generations.", "stop"),
    "unauthenticated": ("The Helmer key was not accepted; enter the Helmer key again.", "stop"),
    "model_unavailable": ("This model is not available to your account or in your region.", "skip"),
    "idempotency_conflict": (
        "Helmer already holds a different job for this file in this run, so it was not sent again.", "skip"),
    "limit": ("Helmer is still at its limit for your account; wait a while, then run this file again.", "wait"),
    "provider_unavailable": ("The model is unavailable right now; try again later.", "retry"),
}
#: The code a status stands for when the gateway sent none.
_CODE_BY_STATUS = {401: "unauthenticated", 402: "insufficient_credits", 429: "limit",
                   503: "provider_unavailable"}


class ProviderError(RuntimeError):
    """A failed provider call.

    Attributes:
        status: HTTP status, or 0 when the request never completed.
        payload: the decoded error envelope, when there was one.
        retry_after: the ``Retry-After`` header in seconds, when sent.
        code: the provider's own error code, when the body carries one.
    """

    def __init__(
        self,
        status: int,
        message: str,
        payload: dict | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}
        self.retry_after = retry_after

    @property
    def code(self):
        error = self.payload.get("error")
        return error.get("code") if isinstance(error, dict) else self.payload.get("code")


def error_message(payload: dict) -> str:
    """Human message out of the provider's error envelope, best effort."""
    if not isinstance(payload, dict):
        return ""
    for key in ("msg", "message", "detail", "error_description"):
        if payload.get(key):
            return str(payload[key])
    error = payload.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "code"):
            if error.get(key):
                return str(error[key])
    if isinstance(error, str) and error:
        return error
    return ""


def classify_error(exc: Exception) -> str:
    """``"fatal"``, ``"retryable"`` or ``"other"``.

    Fatal means the whole batch will fail the same way; retryable means waiting
    helps; other means this one input was wrong and the next may succeed.
    """
    known = _known_code(exc)
    if known:
        return {"stop": "fatal", "skip": "other"}.get(SAYS[known][1], "retryable")
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    # The gateway's own code is the classification; its message is not guessed at.
    guess = not _code(exc)
    text = str(exc).lower()
    if status in FATAL_STATUSES or guess and any(token in text for token in FATAL_TOKENS):
        return "fatal"
    if status in RETRYABLE_STATUSES or guess and any(token in text for token in RETRYABLE_TOKENS):
        return "retryable"
    return "other"


def _code(exc: Exception) -> str | None:
    return exc.code if isinstance(exc, ProviderError) else None


def _known_code(exc: Exception) -> str | None:
    code = _code(exc)
    if code in SAYS:
        return code
    return _CODE_BY_STATUS.get(getattr(exc, "status", None) or getattr(exc, "status_code", None))


def explain(exc: Exception, client: "Client") -> tuple[str, str | None, str]:
    """The engine's own sentence for a failure, the gateway's code, and the
    action: ``skip``, ``wait``, ``retry`` or ``stop``."""
    code = _code(exc)
    status = getattr(exc, "status", None)
    action = {"fatal": "stop", "retryable": "retry"}.get(classify_error(exc), "skip")
    known = _known_code(exc)
    if known:
        sentence, action = SAYS[known]
        if known == "insufficient_credits":
            sentence = sentence.format(balance=_balance(client))
    elif status == 422:
        sentence = str(exc)
    elif status == 200 and code:
        if exc.payload["error"].get("retryable"):
            sentence, action = "The job failed at the provider and nothing was saved; try again later.", "retry"
        else:
            sentence = "The job failed at the provider and nothing was saved."
    elif code:
        sentence = ("The Helmer gateway is having trouble; try again later." if status >= 500
                    else "The Helmer gateway refused this request.")
    else:
        sentence = str(exc)
    return sentence, code, action


def _balance(client: "Client") -> str:
    """Each mode's available credits in dollars (micro-units, 1200000 = $1.20)."""
    try:
        modes = client.request_json("GET", "credits/balance")
    except Exception:  # noqa: BLE001 - the 402 is still reported without it
        return "unknown"
    parts = [
        f"${mode['available'] / 1_000_000:.2f} ({name})"
        for name, mode in modes.items()
        if isinstance(mode, dict) and isinstance(mode.get("available"), (int, float))
    ]
    return " and ".join(parts) or "unknown"


def is_batch_fatal(exc: Exception) -> bool:
    return classify_error(exc) == "fatal"


def is_retryable(exc: Exception) -> bool:
    return classify_error(exc) == "retryable"


def backoff(base_delay: float, attempt: int, *, long_backoff: bool = False,
            exc: Exception | None = None) -> float:
    """Seconds to wait before retry ``attempt`` (0-based).

    A provider's ``Retry-After`` wins when sent; otherwise exponential, with
    jitter, stretched eight times for capacity outages that resolve slowly.
    """
    retry_after = getattr(exc, "retry_after", None)
    if retry_after:
        return max(1.0, min(float(retry_after), RETRY_AFTER_CAP))
    return base_delay * (8 if long_backoff else 2) ** attempt + random.uniform(0, 1)


def request_with_retry(
    client: "Client",
    method: str,
    path: str,
    payload: dict | None,
    *,
    retries: int,
    base_delay: float,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    on_retry: "Callable[[int, int, float, bool], None] | None" = None,
) -> dict:
    """One request, retried while the failure is transient."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return client.request_json(method, path, payload, headers=headers, params=params)
        except Exception as exc:  # noqa: BLE001 - re-raised below
            if not is_retryable(exc) or attempt >= retries:
                raise
            last_exc = exc
            long_backoff = getattr(exc, "status", None) in (502, 503, 504)
            sleep = backoff(base_delay, attempt, long_backoff=long_backoff, exc=exc)
            if on_retry:
                on_retry(attempt + 1, retries, sleep, long_backoff)
            time.sleep(sleep)
    raise last_exc  # pragma: no cover - the loop returns or raises


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The key must never follow a redirect to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError(code, f"Refused a redirect from {req.full_url}: the key stays on its own address")


_OPENER = urllib.request.build_opener(_NoRedirect)


class Client:
    """Minimal JSON client. One instance per batch."""

    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL,
                 timeout: float = DEFAULT_TIMEOUT):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    def request_json(self, method: str, path: str, payload: dict | None = None,
                     *, headers: dict[str, str] | None = None,
                     params: dict[str, str] | None = None) -> dict:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode(params)}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url, data=data, headers={**self._headers, **(headers or {})},
            method=method.upper(),
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from None
        except TimeoutError:
            raise ProviderError(0, f"Request to {self.base_url} timed out") from None
        except urllib.error.URLError as exc:
            raise ProviderError(0, f"Connection to {self.base_url} failed: {exc.reason}") from None
        if not body.strip():
            return {}
        try:
            decoded = json.loads(body)
        except ValueError:
            raise ProviderError(200, f"Unreadable response body: {body[:_MAX_ERROR_CHARS]}") from None
        return decoded if isinstance(decoded, dict) else {"data": decoded}

    def upload(self, path: str, data: bytes) -> dict:
        """POST a file's raw bytes (not JSON); the gateway answers with its input id."""
        request = urllib.request.Request(
            f"{self.base_url}/{path.lstrip('/')}", data=data, method="POST",
            headers={**self._headers, "Content-Type": "application/octet-stream"},
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                decoded = json.loads(response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from None
        except TimeoutError:
            raise ProviderError(0, f"Upload to {self.base_url} timed out") from None
        except urllib.error.URLError as exc:
            raise ProviderError(0, f"Connection to {self.base_url} failed: {exc.reason}") from None
        except ValueError:
            raise ProviderError(200, "Unreadable response to an upload") from None
        return decoded if isinstance(decoded, dict) else {}

    def download(self, url: str) -> bytes:
        """Fetch a result file from the gateway, with the key.

        ``url`` is a path on the gateway's own host; an address on any other
        host is refused, so the key never leaves it.
        """
        url = urljoin(self.base_url, url)
        if urlsplit(url)[:2] != urlsplit(self.base_url)[:2]:
            raise ProviderError(0, f"Refused a download from another address: {url}")
        request = urllib.request.Request(
            url, headers={"Authorization": self._headers["Authorization"], "User-Agent": USER_AGENT}
        )
        try:
            with _OPENER.open(request, timeout=DOWNLOAD_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise ProviderError(exc.code, f"Download failed ({exc.code}) for {url}") from None
        except TimeoutError:
            raise ProviderError(0, f"Download timed out for {url}") from None
        except urllib.error.URLError as exc:
            raise ProviderError(0, f"Download failed for {url}: {exc.reason}") from None

    def _http_error(self, exc: urllib.error.HTTPError) -> ProviderError:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            payload = json.loads(raw)
            payload = payload if isinstance(payload, dict) else {}
        except ValueError:
            payload = {}
        message = error_message(payload) or raw.strip()[:_MAX_ERROR_CHARS] or exc.reason
        retry_after = None
        header = exc.headers.get("Retry-After") if exc.headers else None
        if header:
            try:
                retry_after = float(header)
            except (TypeError, ValueError):
                retry_after = None
        return ProviderError(exc.code, str(message), payload, retry_after)
