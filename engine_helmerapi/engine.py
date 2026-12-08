"""The Engine: one interface, one entry point, no provider knowledge in the
Generator.

``Engine(profile, output_dir, api_key, on_progress)`` and ``run(inputs) ->
list[OutputFile]``. Everything provider-specific lives in the sibling modules;
everything the Generator sees is here.

The shape of a run, per input file:

1. preflight once per batch — endpoint, key, concurrency;
2. per file: build the request from the profile, the catalogue entry and the
   file; submit; poll; download; save;
3. per file: exactly one result per saved file, or one error result that names
   the file it would have written.

What it refuses to do, on purpose: invent a media key, send an undeclared
parameter, treat a provider's empty answer as a success, or keep spending after
an error that will fail every remaining file.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from . import hosts, outputs, tasks, transport
from .catalog import Catalog, EndpointSpec, load_catalog
from .datatypes import EngineError, InputFile, OutputFile, ProgressEvent
from .payloads import build_input, compose_prompt, primary_key

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_TASK_TIMEOUT = 3600.0

#: The provider's own paths. A new engine changes these three constants and
#: nothing else in this file.
SUBMIT_PATH = "generations"
STATUS_PATH = "generations/{id}"


class Engine:
    PLATFORM: str = "helmerapi"
    PROVIDER_NAME: str = "Helmer API"
    PROVIDER_HOMEPAGE: str = "https://helmer.sh"
    API_KEY_ENV_VAR: str = "HELMER_API_KEY"
    API_KEY_PATTERN: str = r".+"
    BASE_URL: str = transport.DEFAULT_BASE_URL

    def __init__(
        self,
        profile: dict,
        output_dir: str | Path,
        api_key: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ):
        self._profile = profile
        self._output_dir = Path(output_dir)
        self._api_key = api_key
        self._on_progress = on_progress
        self._prefix = profile.get("prompt_prefix", "")
        self._suffix = profile.get("prompt_suffix", "")
        self._base_url = str(profile.get("base_url") or profile.get("api_base_url") or self.BASE_URL)
        self._run_id = str(profile.get("run_id") or uuid4().hex)
        self._rerun = int(profile.get("rerun") or 0)
        self._poll_interval = _non_negative_float(profile.get("poll_interval"), DEFAULT_POLL_INTERVAL)
        self._task_timeout = _non_negative_float(profile.get("timeout_seconds"), DEFAULT_TASK_TIMEOUT)
        self._concurrency = profile.get("concurrency", 1)
        self._catalog: Catalog = load_catalog()
        self._client_instance: transport.Client | None = None
        self._client_lock = threading.Lock()
        self._consecutive_retryable = 0
        self._counter_lock = threading.Lock()
        self._uploaded: dict[str, str] = {}
        self._upload_lock = threading.Lock()

    # ── entry point ───────────────────────────────────────────────────────

    def run(self, inputs: list[InputFile]) -> list[OutputFile]:
        self._validate_preflight()
        self._output_dir.mkdir(parents=True, exist_ok=True)
        if self._concurrency > 1 and len(inputs) > 1:
            from . import runner

            return runner.run_batch(self, inputs)
        return self._run_serial(inputs)

    def _run_serial(self, inputs: list[InputFile]) -> list[OutputFile]:
        results: list[OutputFile] = []
        total = len(inputs)
        stop = threading.Event()
        for index, item in enumerate(inputs):
            results.extend(self._run_one(index, total, item, stop))
            if stop.is_set():
                break
        return results

    # ── one input file ────────────────────────────────────────────────────

    def _run_one(
        self, index: int, total: int, item: InputFile, stop: threading.Event | None = None
    ) -> list[OutputFile]:
        spec = self._catalog.get(self._profile["endpoint"])
        params = dict(self._profile.get("parameters", {}))
        media_type = self._media_type(spec)

        stem = item.path.stem
        current = index + 1
        prefix = f"[{current}/{total}]"
        rel_dir = str(item.metadata.get("relative_dir", "") or "")
        dest_dir = self._output_dir / rel_dir if rel_dir else self._output_dir
        ext = outputs.default_extension(self._profile, media_type)
        expected = dest_dir / f"{outputs.output_name(stem, index, ext)}"

        delay = float(self._profile.get("delay_between_requests", 0.0))
        if index > 0 and delay > 0:
            time.sleep(delay)

        prompt = compose_prompt(self._profile, item)
        if spec.prompt_required and not prompt:
            self._emit(f"{prefix} Empty prompt after applying prefix/suffix", level="error")
            return [self._error(item, expected, media_type, "Empty prompt after applying prefix/suffix")]

        self._emit(f"{prefix} 📡 Calling {self.PROVIDER_NAME} ({spec.model})...")
        self._emit(f"{prefix} 📝 Markdown: {item.path.name}")

        api_payload: dict | None = None
        try:
            api_payload, warnings = build_input(self._profile, spec, params, prompt, item)
            for warning in warnings:
                self._emit(f"{prefix} ⚠️  {warning}", level="warning")

            inputs = self._upload_references(api_payload, primary_key(self._profile, spec), item)
            started = time.monotonic()
            record = self._dispatch(spec.model, api_payload, item, prefix, inputs)
            elapsed = time.monotonic() - started
            urls = tasks.output_urls(record)
            self._emit(f"{prefix} 📦 Payload: {api_payload}")
            saved = self._save_results(
                urls, media_type, stem, index, prefix, current, total, rel_dir
            )
            if not saved:
                return [
                    self._error(
                        item,
                        expected,
                        media_type,
                        f"No output returned from {self.PROVIDER_NAME}",
                        api_payload=api_payload,
                    )
                ]
            self._reset_breaker()
            return [
                OutputFile(
                    source_path=item.path,
                    path=saved_path,
                    status="ok",
                    media_type=media_type,
                    metadata={
                        "api_payload": api_payload,
                        "generation_id": record["id"],
                        "model": spec.model,
                        "charged_credits": (record.get("cost") or {}).get("charged_credits"),
                        "timings": tasks.timings(record, elapsed),
                    },
                )
                for saved_path in saved
            ]

        except EngineError as exc:
            self._emit(f"{prefix} Error: {exc}", level="error", current=current,
                       total=total, api_payload=api_payload)
            return [self._error(item, expected, media_type, str(exc), api_payload=api_payload)]

        except Exception as exc:  # noqa: BLE001 - classified, then reported per file
            sentence, code, action = transport.explain(exc, self._client())
            self._emit(f"{prefix} Error: {sentence}", level="error", current=current,
                       total=total, api_payload=api_payload)
            output = self._error(item, expected, media_type, sentence, api_payload=api_payload,
                                 error_code=code, action=action)
            if transport.is_batch_fatal(exc):
                self._emit(f"{prefix} 🛑 The run stops here.", level="error")
                if stop is not None:
                    stop.set()
                return [output]
            if transport.is_retryable(exc):
                count = self._note_retryable()
                circuit_max = int(self._profile.get("circuit_breaker_max", 3))
                if count >= circuit_max:
                    self._emit(
                        f"{prefix} 🛑 Circuit breaker tripped after {count} "
                        f"consecutive temporary failures — aborting batch.",
                        level="error",
                    )
                    if stop is not None:
                        stop.set()
                    return [output]
            else:
                self._reset_breaker()
            return [output]

    # ── provider calls ────────────────────────────────────────────────────

    def _upload_references(self, payload: dict, primary: str, item: InputFile) -> list[dict]:
        """Move the local reference files out of ``payload`` into gateway inputs.

        Only ids reach the gateway: never a path, a file name or an address.
        """
        slots = set(item.references)
        if item.reference_urls:
            slots.add(primary)
        inputs = []
        for slot in sorted(slots):
            value = payload.pop(slot, None)
            for ref in [value] if isinstance(value, str) else value or []:
                inputs.append({"slot": slot, "input_id": self._upload(ref)})
        return inputs

    def _upload(self, ref: str) -> str:
        if ref.lower().startswith(("http://", "https://")):
            raise EngineError(
                f"Reference {ref} is a web address; the gateway takes only local files as references"
            )
        with self._upload_lock:
            if ref not in self._uploaded:
                path = Path(ref)
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    raise EngineError(f"Cannot read reference {path.name}: {exc.strerror or exc}") from None
                try:
                    answer = self._client().upload("generations/inputs", data)
                except transport.ProviderError as exc:
                    if exc.status in (413, 422):
                        raise EngineError(f"{path.name}: {exc}") from None
                    raise
                if not answer.get("input_id"):
                    raise EngineError(f"The gateway accepted {path.name} but returned no input id")
                self._uploaded[ref] = str(answer["input_id"])
            return self._uploaded[ref]

    def _dispatch(
        self, model: str, payload: dict, item: InputFile, prefix: str, inputs: list[dict]
    ) -> dict:
        """Submit the job, wait for it, return its terminal record."""
        request = self._make_request(prefix)
        source = str(item.path)
        # The same key on every network retry; only a person's re-run changes it.
        key = hashlib.sha256(f"{self._run_id}\n{source}\n{self._rerun}".encode()).hexdigest()
        body = tasks.submit_body(model, payload, str(self._profile.get("project") or ""), source, inputs)
        job = tasks.submit(
            request, SUBMIT_PATH, body, headers={"Idempotency-Key": key}, emit=self._emit, prefix=prefix
        )
        return tasks.await_job(
            request,
            job,
            status_path=STATUS_PATH,
            poll_interval=self._poll_interval,
            timeout=self._task_timeout,
            emit=self._emit,
            prefix=prefix,
        )

    def _make_request(self, prefix: str) -> Callable[..., dict]:
        """A retrying request function bound to this batch's retry policy."""

        def note(attempt: int, total: int, sleep: float, long_backoff: bool) -> None:
            label = "model unavailable" if long_backoff else "rate limit"
            self._emit(f"{prefix} ⏳ {label}, retry {attempt}/{total} in {sleep:.1f}s")

        def request(
            method: str,
            path: str,
            payload: dict | None = None,
            *,
            headers: dict[str, str] | None = None,
            params: dict[str, str] | None = None,
        ) -> dict:
            return transport.request_with_retry(
                self._client(),
                method,
                path,
                payload,
                headers=headers,
                params=params,
                retries=int(self._profile.get("retry_on_429", 4)),
                base_delay=float(self._profile.get("retry_base_delay", 2.0)),
                on_retry=note,
            )

        return request

    # ── outputs ───────────────────────────────────────────────────────────

    def _save_results(
        self,
        urls: list[str],
        media_type: str,
        stem: str,
        index: int,
        prefix: str,
        current: int,
        total: int,
        rel_dir: str,
    ) -> list[Path]:
        dest_dir = self._output_dir / rel_dir if rel_dir else self._output_dir

        def on_saved(dest: Path) -> None:
            self._emit(
                f"{prefix} 💾 Saved: {dest.name}",
                current=current,
                total=total,
                saved_path=dest,
            )

        return outputs.save_results(
            self._client(),
            dest_dir,
            urls,
            media_type,
            stem,
            index,
            on_download=lambda: self._emit(f"{prefix} ⬇️  Downloading..."),
            on_saved=on_saved,
        )

    def _error(
        self,
        item: InputFile,
        expected: Path,
        media_type: str,
        message: str,
        api_payload: dict | None = None,
        error_code: str | None = None,
        action: str = "skip",
    ) -> OutputFile:
        metadata = {"error_code": error_code, "action": action}
        if api_payload:
            metadata["api_payload"] = api_payload
        return OutputFile(
            source_path=item.path,
            status="error",
            error_msg=message,
            media_type=media_type,
            expected_path=expected,
            metadata=metadata,
        )

    # ── preflight ─────────────────────────────────────────────────────────

    def _validate_preflight(self) -> None:
        if not self._profile.get("endpoint"):
            raise EngineError("Missing or empty 'endpoint' in profile")
        if (
            isinstance(self._concurrency, bool)
            or not isinstance(self._concurrency, int)
            or self._concurrency < 1
        ):
            raise EngineError(
                f"Invalid 'concurrency' in profile: {self._concurrency!r} — "
                "must be a whole number >= 1"
            )
        url = urlsplit(self._base_url)
        if url.scheme != "https" or url.hostname not in hosts.ALLOWED_HOSTS:
            raise EngineError(
                f"Refusing {self._base_url}: the address must be https on one of "
                f"{', '.join(hosts.ALLOWED_HOSTS)}"
            )
        if not self._resolve_api_key():
            raise EngineError(f"{self.API_KEY_ENV_VAR} not set in environment or .env file")

    def _resolve_api_key(self) -> str:
        if self._api_key:
            return self._api_key
        return os.environ.get(self.API_KEY_ENV_VAR, "")

    def _client(self) -> transport.Client:
        with self._client_lock:
            if self._client_instance is None:
                timeout = _positive_float(self._profile.get("http_timeout"), transport.DEFAULT_TIMEOUT)
                self._client_instance = transport.Client(
                    api_key=self._resolve_api_key(), base_url=self._base_url, timeout=timeout
                )
            return self._client_instance

    # ── small state ───────────────────────────────────────────────────────

    def _media_type(self, spec: EndpointSpec | None = None) -> str:
        value = self._profile.get("media_type")
        if value:
            return str(value)
        if spec is not None:
            return {"image": "image", "video": "video", "text": "text", "audio": "audio"}.get(
                spec.kind, "image"
            )
        return "image"

    def _note_retryable(self) -> int:
        with self._counter_lock:
            self._consecutive_retryable += 1
            return self._consecutive_retryable

    def _reset_breaker(self) -> None:
        with self._counter_lock:
            self._consecutive_retryable = 0

    # ── progress ──────────────────────────────────────────────────────────

    def _emit(
        self,
        message: str,
        level: str = "info",
        current: int = 0,
        total: int = 0,
        saved_path: Path | None = None,
        api_payload: dict | None = None,
    ) -> None:
        if self._on_progress:
            self._on_progress(
                ProgressEvent(
                    message=message,
                    level=level,
                    current=current,
                    total=total,
                    saved_path=saved_path,
                    api_payload=api_payload,
                )
            )


def _positive_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _non_negative_float(value: Any, default: float) -> float:
    """Like :func:`_positive_float`, but 0 is a real value (poll immediately)."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default
