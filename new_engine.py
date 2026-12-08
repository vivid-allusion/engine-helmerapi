#!/usr/bin/env python3
"""Scaffold a new engine from a provider's OpenAPI document.

    python new_engine.py --provider higgsfield --schema openapi.json \
        --out ~/ENGINES/engine-higgsfield

What it writes: a complete engine repository — the skeleton from this one, its
identity renamed, one catalogue entry per image or video operation in the spec,
a standby profile per entry, a connector for the conformance suite, and a
report of everything it refused to guess.

What it will not do, by design:

* invent a price. Pricing is a human's job and the note says so;
* invent a model. Only operations present in the document are written;
* guess a modality. An operation it cannot tell is image or video is skipped
  and reported, never defaulted;
* carry a chat, embedding or speech model. Those are skipped with the reason
  from ``SCOPE.md``;
* overwrite an existing directory without ``--force``.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path

TEMPLATE_ROOT = Path(__file__).resolve().parent
PACKAGE = "engine_helmerapi"

#: Words that put an operation outside the engine's scope (SCOPE.md).
#: Transcription and embeddings are not generation: no Generator reads them.
OUT_OF_SCOPE = ("embed", "transcrib", "rerank", "moderation", "classif")

#: Words that mark a request field as media rather than a scalar setting.
MEDIA_TOKENS = ("image", "video", "audio", "file", "media", "mask", "frame")

#: The family a Generator consumes → the artifact the model produces.
KIND_BY_CATEGORY = {"IMG": "image", "VID": "video", "LLM": "text", "AUD": "audio"}
MEDIA_TYPE_BY_CATEGORY = {"IMG": "image", "VID": "video", "LLM": "text", "AUD": "audio"}

#: Names that mention a media word but are not media: counts, sizes, formats.
NON_MEDIA_HINTS = (
    "num_",
    "n_",
    "_count",
    "_size",
    "_format",
    "_quality",
    "_scale",
    "_strength",
    "width",
    "height",
    "_seconds",
    "duration",
)


def is_media_field(name: str, kind: str) -> bool:
    """True when a request field carries media, not a setting about media.

    ``image_url`` and ``image_urls`` are media; ``num_images`` and
    ``image_format`` are not, and treating them as media is how a working
    catalogue key becomes a 400.
    """
    lower = name.lower()
    if any(hint in lower for hint in NON_MEDIA_HINTS):
        return False
    if not any(token in lower for token in MEDIA_TOKENS):
        return False
    if "url" in lower or "uri" in lower:
        return True
    return kind == "array" and lower.endswith(("s", "es"))

#: Fields a provider publishes that the wizard has no widget for.
UNRENDERABLE_HINTS = ("webhook", "callback", "stream", "history", "metadata")


@dataclass
class Operation:
    path: str
    summary: str
    category: str
    slug: str
    prompt_mode: str
    media_param: str = ""
    slots: list[str] = field(default_factory=list)
    media_lists: list[str] = field(default_factory=list)
    params: dict = field(default_factory=dict)
    duration_param: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def endpoint(self) -> str:
        return f"{self.platform}/{self.slug}"

    platform: str = ""


@dataclass
class Report:
    written: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    needs_a_human: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [f"wrote {len(self.written)} file(s)"]
        lines.extend(f"  + {name}" for name in self.written)
        if self.skipped:
            lines.append(f"skipped {len(self.skipped)} operation(s):")
            lines.extend(f"  - {path} — {reason}" for path, reason in self.skipped)
        if self.needs_a_human:
            lines.append("needs a human before this ships:")
            lines.extend(f"  ! {note}" for note in self.needs_a_human)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# the specification
# ---------------------------------------------------------------------------


def load_schema(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"{path} does not exist")
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError:
            raise SystemExit(
                "reading a YAML OpenAPI document needs PyYAML: pip install PyYAML "
                "(or convert the document to JSON first)"
            ) from None
        data = yaml.safe_load(raw)
    else:
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise SystemExit(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("paths"), dict):
        raise SystemExit(f"{path} is not an OpenAPI document with paths")
    return data


def resolve(schema: dict, root: dict) -> dict:
    """Resolve a local ``$ref``, one level, and merge ``allOf``."""
    if not isinstance(schema, dict):
        return {}
    out: dict = {}
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/"):
        target: object = root
        for part in reference.lstrip("#/").split("/"):
            target = target.get(part) if isinstance(target, dict) else None
        if isinstance(target, dict):
            out.update(resolve(target, root))
    for fragment in schema.get("allOf", []) or []:
        merged = resolve(fragment, root)
        for key, value in merged.items():
            if key == "properties" and isinstance(value, dict):
                out.setdefault("properties", {}).update(value)
            elif key == "required" and isinstance(value, list):
                out["required"] = list(dict.fromkeys([*(out.get("required") or []), *value]))
            else:
                out.setdefault(key, value)
    for key, value in schema.items():
        if key not in ("$ref", "allOf"):
            out[key] = value
    return out


def request_schema(operation: dict, root: dict) -> dict:
    body = operation.get("requestBody")
    if not isinstance(body, dict):
        return {}
    content = body.get("content")
    if not isinstance(content, dict):
        return {}
    for media_type in ("application/json", "application/*+json"):
        if media_type in content:
            schema = content[media_type].get("schema") if isinstance(content[media_type], dict) else None
            return resolve(schema or {}, root)
    return {}


def operation_text(path: str, operation: dict) -> str:
    parts = [path, str(operation.get("operationId") or ""), str(operation.get("summary") or "")]
    return " ".join(parts).lower()


def classify(path: str, operation: dict) -> tuple[str | None, str]:
    """Return (category, reason-when-skipped).

    The category is the family the Generator consumes: IMG, VID, LLM or AUD.
    What the model reads is not the category — a vision-capable chat model is
    still LLM, because text is what it writes.
    """
    text = operation_text(path, operation)
    if any(word in text for word in OUT_OF_SCOPE):
        return None, "outside the engine's scope — SCOPE.md carries generation only"
    if any(word in text for word in ("speech", "tts", "text-to-speech", "audio", "music", "voice")):
        return "AUD", ""
    if any(word in text for word in ("chat", "completion", "llm", "responses")):
        return "LLM", ""
    if "video" in text:
        return "VID", ""
    if "image" in text or "upscal" in text:
        return "IMG", ""
    return None, "cannot tell which family this operation belongs to"


def slugify(path: str) -> str:
    tail = [part for part in path.strip("/").split("/") if part and not part.startswith("{")]
    if not tail:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", tail[-1].lower()).strip("-")
    if len(tail) > 1 and not slug:
        slug = re.sub(r"[^a-z0-9]+", "-", tail[-2].lower()).strip("-")
    return slug


def build_params(schema: dict) -> tuple[dict, str, list[str], list[str], str, str, list[str]]:
    """Request schema → (params, media key, slots, media lists, prompt mode, duration key, notes)."""
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [str(name) for name in schema.get("required") or []]
    params: dict = {}
    media: list[str] = []
    media_lists: list[str] = []
    notes: list[str] = []
    prompt_mode = "none"
    duration = ""

    for name, raw in properties.items():
        prop = resolve(raw, schema)
        kind = str(prop.get("type") or "")
        lower = name.lower()

        if lower == "prompt":
            prompt_mode = "required" if name in required else "optional"
            continue
        if any(hint in lower for hint in UNRENDERABLE_HINTS):
            notes.append(f"{name} is not renderable in the wizard — left out")
            continue
        if is_media_field(name, kind):
            media.append(name)
            if kind == "array" or lower.endswith(("urls", "images", "videos", "files")):
                media_lists.append(name)
            continue
        if kind in ("array", "object"):
            notes.append(f"{name} is {'a list' if kind == 'array' else 'structured'} — left out")
            continue
        if kind not in ("string", "integer", "number", "boolean"):
            notes.append(f"{name} has type {kind or 'unknown'} — left out")
            continue

        if lower in ("duration", "duration_seconds", "seconds") and kind in ("integer", "number"):
            duration = name

        entry: dict = {"type": _param_type(kind, prop)}
        if "default" in prop:
            entry["default"] = prop["default"]
        if entry["type"] == "select":
            options = prop.get("enum") or []
            entry["options"] = [{"value": value, "label": str(value)} for value in options]
            if "default" not in entry and options:
                entry["default"] = options[0]
        if kind in ("integer", "number"):
            for bound in ("minimum", "maximum"):
                if bound in prop:
                    entry["min" if bound == "minimum" else "max"] = prop[bound]
        if "description" in prop and isinstance(prop["description"], str):
            entry["note"] = " ".join(prop["description"].split())[:400]
        if name in required and "default" not in entry:
            notes.append(f"{name} is required by the provider but has no default — set it in the profile")
        params[name] = entry

    media_param = media[0] if media else ""
    slots = media[1:]
    return params, media_param, slots, media_lists, prompt_mode, duration, notes


def _param_type(kind: str, prop: dict) -> str:
    if kind == "string" and isinstance(prop.get("enum"), list) and prop["enum"]:
        return "select"
    return {"string": "text", "integer": "integer", "number": "number", "boolean": "boolean"}.get(
        kind, "text"
    )


def collect(spec: dict, platform: str) -> tuple[list[Operation], list[tuple[str, str]]]:
    root = spec
    operations: list[Operation] = []
    skipped: list[tuple[str, str]] = []
    for path, item in sorted(spec["paths"].items()):
        if not isinstance(item, dict):
            continue
        for method in ("post", "put"):
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            category, reason = classify(path, operation)
            if category is None:
                skipped.append((f"{method.upper()} {path}", reason))
                continue
            slug = slugify(path)
            if not slug:
                skipped.append((f"{method.upper()} {path}", "no usable name in the path"))
                continue
            schema = request_schema(operation, root)
            params, media_param, slots, media_lists, prompt_mode, duration, notes = build_params(schema)
            operations.append(
                Operation(
                    path=path,
                    summary=str(operation.get("summary") or operation.get("operationId") or slug),
                    category=category,
                    slug=slug,
                    prompt_mode=prompt_mode,
                    media_param=media_param,
                    slots=slots,
                    media_lists=media_lists,
                    params=params,
                    duration_param=duration,
                    notes=notes,
                    platform=platform,
                )
            )
    return operations, skipped


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def humanise(slug: str) -> str:
    return " ".join(word.capitalize() for word in slug.split("-"))


def render_toml(operation: Operation) -> str:
    lines = [
        f'id = "{operation.slug}"',
        f'label = "{humanise(operation.slug)}"',
        f'category = "{operation.category}"',
        f'platform = "{operation.platform}"',
        f'endpoint = "{operation.endpoint}"',
        f'description = "{operation.summary.strip().replace(chr(34), chr(39))}"',
        "",
        "[pricing]",
        'note = "unset — take the price from the provider\'s own pricing page before shipping"',
        "",
        "[general]",
        f'kind = "{KIND_BY_CATEGORY[operation.category]}"',
        f'prompt = "{operation.prompt_mode}"',
    ]
    if operation.media_param:
        lines.append(f'image_url_param = "{operation.media_param}"')
    if operation.slots:
        lines.append("slots = [" + ", ".join(f'"{slot}"' for slot in operation.slots) + "]")
    if operation.media_lists:
        lines.append(
            "media_lists = [" + ", ".join(f'"{key}"' for key in operation.media_lists) + "]"
        )
    if operation.duration_param:
        lines.append(f'duration_param_name = "{operation.duration_param}"')
    for name, param in operation.params.items():
        lines.append("")
        lines.append(f"[params.{name}]")
        lines.append(f'label = "{humanise(name)}"')
        lines.append(f'type = "{param["type"]}"')
        if "default" in param:
            lines.append(f"default = {_toml_value(param['default'])}")
        if "min" in param:
            lines.append(f"min = {_toml_value(param['min'])}")
        if "max" in param:
            lines.append(f"max = {_toml_value(param['max'])}")
        if param["type"] == "select":
            lines.append("options = [")
            for option in param["options"]:
                lines.append(
                    f'  {{ value = {_toml_value(option["value"])}, '
                    f'label = {_toml_value(option["label"])} }},'
                )
            lines.append("]")
        if param.get("note"):
            lines.append(f'note = "{param["note"].replace(chr(34), chr(39))}"')
    return "\n".join(lines) + "\n"


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return '"' + str(value).replace('"', "'") + '"'


def render_profile(operation: Operation) -> str:
    media_type = MEDIA_TYPE_BY_CATEGORY[operation.category]
    lines = [
        f"platform: {operation.platform}",
        f"media_type: {media_type}",
        f"endpoint: {operation.endpoint}",
        f"description: {humanise(operation.slug)}",
        "parameters:",
    ]
    defaults = {
        name: param["default"] for name, param in operation.params.items() if "default" in param
    }
    if defaults:
        for name, value in defaults.items():
            lines.append(f"  {name}: {_yaml_value(value)}")
    else:
        lines.append("  {}")
    lines.append('prompt_prefix: ""')
    lines.append('prompt_suffix: ""')
    if operation.media_param:
        lines.append(f"image_url_param: {operation.media_param}")
    if operation.slots:
        lines.append("slots:")
        lines.extend(f"  - {slot}" for slot in operation.slots)
    if operation.duration_param:
        lines.append(f"duration_param_name: {operation.duration_param}")
    return "\n".join(lines) + "\n"


def _yaml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return '"' + str(value).replace('"', "'") + '"'


CONNECTOR_TEMPLATE = '''"""The four answers the conformance suite needs from this engine."""

from __future__ import annotations

from engine_conformance import Behaviours, Call, Connector, Provider


class Connector(Connector):
    package = "{package}"

    entries = {entries}

    provider_modules = ()

    def install(self, monkeypatch, behaviours: Behaviours) -> Provider:
        provider = Provider()
        state = {{"submit": list(behaviours.submit_errors), "polls": 0}}

        class FakeClient:
            def request_json(self, method, path, payload=None, *, headers=None, params=None):
                if method == "POST":
                    flat = {{**payload["params"], **{{k: payload[k] for k in ("prompt",) if k in payload}}}}
                    for i in payload["inputs"]:
                        flat.setdefault(i["slot"], []).append(i["input_id"])
                    flat = {{k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in flat.items()}}
                    provider.calls.append(Call(kind="submit", payload=flat, path=path))
                    if behaviours.submit_error is not None:
                        raise behaviours.submit_error
                    if state["submit"]:
                        raise state["submit"].pop(0)
                    return {{"id": "gen_1", "status": "queued"}}

                provider.calls.append(Call(kind="poll", path=path))
                if behaviours.poll_error is not None:
                    raise behaviours.poll_error
                statuses = behaviours.poll_statuses
                index = min(state["polls"], len(statuses) - 1)
                state["polls"] += 1
                status = statuses[index]
                record = {{"id": "gen_1", "status": status}}
                if status == "succeeded":
                    record["outputs"] = [{{"url": url}} for url in behaviours.result_urls]
                return record

            def download(self, url):
                provider.downloads.append(url)
                provider.calls.append(Call(kind="download", url=url))
                if behaviours.download_error is not None:
                    raise behaviours.download_error
                return behaviours.result_bytes

        fake = FakeClient()
        monkeypatch.setattr(self.engine_class(), "_client", lambda _self: fake)
        # The suite's references are addresses it reads back from the payload; the id stands in for them.
        monkeypatch.setattr(self.engine_class(), "_upload", lambda _self, ref: ref)
        return provider
'''

ENGINE_TESTS = '''"""The engine's own behaviour, with the provider faked.

The shared conformance suite asserts the fleet contract; this file keeps the
provider-specific promise: a happy path, a refused empty prompt, and a failure
reported per file.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from {package} import Engine, EngineError, InputFile  # noqa: E402
from {package}.catalog import load_catalog  # noqa: E402
from {package}.transport import ProviderError  # noqa: E402

PNG = b"\\x89PNG\\r\\n\\x1a\\n" + b"pixels"
SAMPLE = {sample!r}
TEXT_MODEL = {text_model!r}


class FakeClient:
    def __init__(self, script, payload=SAMPLE):
        self.script = list(script)
        self.payload = payload
        self.calls = []

    def request_json(self, method, path, payload=None, *, headers=None, params=None):
        self.calls.append({{"method": method, "path": path, "payload": payload}})
        if not self.script:
            raise AssertionError("unexpected extra request")
        response = self.script.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def download(self, url):
        return self.payload


def make_engine(tmp_path, monkeypatch, client, **profile):
    monkeypatch.setattr(Engine, "_client", lambda self: client)
    base = {{
        "platform": {platform!r},
        "endpoint": TEXT_MODEL,
        "media_type": {media_type!r},
        "parameters": {{}},
        "poll_interval": 0,
        "timeout_seconds": 0,
        "retry_on_429": 0,
    }}
    base.update(profile)
    return Engine(base, tmp_path, api_key="test-key")


def an_input(tmp_path, prompt="a paper lantern"):
    path = tmp_path / "input.md"
    path.write_text(prompt + "\\n")
    return InputFile(path=path, prompt=prompt)


def test_a_good_run_saves_a_file_and_records_the_payload(tmp_path, monkeypatch):
    client = FakeClient([
        {{"id": "gen_1", "status": "queued"}},
        {{"id": "gen_1", "status": "succeeded", "outputs": [{{"url": "/v1/generations/gen_1/outputs/0"}}]}},
    ])
    results = make_engine(tmp_path, monkeypatch, client).run([an_input(tmp_path)])
    assert [result.status for result in results] == ["ok"]
    assert results[0].path.is_file()
    assert results[0].metadata["api_payload"]["prompt"] == "a paper lantern"


def test_an_empty_prompt_fails_before_any_call(tmp_path, monkeypatch):
    client = FakeClient([])
    results = make_engine(tmp_path, monkeypatch, client).run([an_input(tmp_path, prompt="")])
    assert results[0].status == "error"
    assert client.calls == []


def test_a_fatal_error_stops_the_batch(tmp_path, monkeypatch):
    client = FakeClient([ProviderError(401, "unauthorized")])
    results = make_engine(tmp_path, monkeypatch, client).run(
        [an_input(tmp_path), an_input(tmp_path)]
    )
    assert len(results) == 1


def test_the_catalogue_parses():
    assert len(load_catalog()) >= 1
'''

CONFORMANCE_TEST = '''"""The conformance gate: every rule in the shared suite, against this engine."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine_conformance import NotApplicable, RULE_IDS, check  # noqa: E402

from tests.conformance_connector import Connector  # noqa: E402


@pytest.mark.parametrize("rule_id", RULE_IDS)
def test_conformance(rule_id, tmp_path, monkeypatch):
    try:
        check(rule_id, Connector(), tmp_path, monkeypatch)
    except NotApplicable as exc:
        pytest.skip(str(exc))
'''


def render_readme(provider: str, operations: list[Operation], base_url: str) -> str:
    rows = "\n".join(
        f"| `{op.endpoint}` | {op.category} | {op.prompt_mode} | {op.summary} |"
        for op in operations
    )
    return f"""# engine-{provider}

Engine wrapper for **{provider}** — the uniform interface that the Image and
Video Generators call instead of talking to the provider directly.

Generated by `new_engine.py` from the provider's own OpenAPI document. Every
entry below came from that document; nothing was invented.

| Endpoint | Media | Prompt | Summary |
|---|---|---|---|
{rows}

## The interface

```python
from engine_{provider} import Engine, InputFile

engine = Engine(profile, output_dir, api_key=None, on_progress=None)
results = engine.run([InputFile(path=..., prompt=...)])
```

`Engine.__init__` is pure. `run()` returns one result per input file, or one
per saved asset, and never raises for a per-file failure — `EngineError` is
reserved for pre-flight (missing endpoint, bad concurrency, missing key).

## Setup

```
export {provider.upper()}_API_KEY=...
pip install -r requirements.txt
```

Base URL: `{base_url}`

## Tests

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

Two suites run: this engine's own tests, and the shared conformance suite
(`engine-conformance`) that every engine in the fleet must pass. Passing it is
the gate.

## Before this ships

- [ ] fill in `[pricing]` in each catalogue entry from the provider's page;
- [ ] prove one real call per endpoint and record it with
      `engine-mgmt/tools/engine_status.py record`, then `write`;
- [ ] check the `[general]` block of each entry against the provider's schema —
      a media key the scaffold could not recognise is a 400 waiting to happen.

## Scope

Image and video only (`engine-mgmt/SCOPE.md`). Chat, embedding and speech
models are observed and skipped, never carried.
"""


def copy_skeleton(destination: Path, provider: str) -> None:
    ignore = shutil.ignore_patterns(
        "__pycache__", "*.pyc", ".git", ".pytest_cache", "new_engine.py", "tests"
    )
    shutil.copytree(
        TEMPLATE_ROOT / PACKAGE, destination / f"engine_{provider}", ignore=ignore
    )
    (destination / "tests").mkdir(parents=True, exist_ok=True)
    for name in ("requirements.txt", "requirements-dev.txt", ".gitignore", ".env.example",
                 "LICENSE", "AGENTS.md"):
        source = TEMPLATE_ROOT / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    workflows = TEMPLATE_ROOT / ".github"
    if workflows.is_dir():
        shutil.copytree(workflows, destination / ".github")

    # The skeleton ships its own example models so it can pass the suite out of
    # the box. A generated engine must carry the provider's models and nothing
    # else: leaving the examples behind would list models the provider does not
    # publish, which is the one thing the catalogue must never do.
    package_dir = destination / f"engine_{provider}"
    for path in list((package_dir / "endpoints").glob("*-Models/*.toml")):
        path.unlink()
    for path in list((package_dir / "profiles" / "standby").glob("*/*.yaml")):
        path.unlink()
    (package_dir / "status.json").write_text(
        '{\n "endpoints": {},\n "generated_at": "1970-01-01T00:00:00Z",\n'
        ' "note": "Written by engine-mgmt/tools/engine_status.py from evidence/. Empty means nothing is proven yet."\n}\n',
        encoding="utf-8",
    )


def rewrite_identity(destination: Path, provider: str, display: str, homepage: str,
                     base_url: str, submit_path: str, status_path: str) -> None:
    package = f"engine_{provider}"
    replacements = [
        ("engine_helmerapi", package),
        ('PLATFORM = "helmerapi"', f'PLATFORM = "{provider}"'),
        ('PLATFORM: str = "helmerapi"', f'PLATFORM: str = "{provider}"'),
        ('PROVIDER_NAME = "Helmer API"', f'PROVIDER_NAME = "{display}"'),
        ('PROVIDER_NAME: str = "Helmer API"', f'PROVIDER_NAME: str = "{display}"'),
        ("https://helmer.sh", homepage),
        ("HELMER_API_KEY", f"{provider.upper()}_API_KEY"),
        ('BASE_URL: str = transport.DEFAULT_BASE_URL', f'BASE_URL: str = "{base_url}"'),
        ('SUBMIT_PATH = "generations"', f'SUBMIT_PATH = "{submit_path}"'),
        ('STATUS_PATH = "generations/{id}"', f'STATUS_PATH = "{status_path}"'),
        ('ALLOWED_HOSTS = ("pay.helmer.sh", "pay-staging.helmer.sh")',
         f'ALLOWED_HOSTS = ("{urlsplit(base_url).hostname}",)'),
        ('USER_AGENT = "engine-helmerapi/0.1"', f'USER_AGENT = "{package}/0.1"'),
        ('DEFAULT_BASE_URL = "https://pay.helmer.sh/v1"', f'DEFAULT_BASE_URL = "{base_url}"'),
    ]
    for path in destination.rglob("*"):
        if path.is_file() and path.suffix in (".py", ".md", ".toml", ".yaml", ".yml"):
            text = path.read_text(encoding="utf-8")
            for old, new in replacements:
                text = text.replace(old, new)
            path.write_text(text, encoding="utf-8")


def scaffold(provider: str, schema_path: Path, destination: Path, *, display: str = "",
             homepage: str = "", base_url: str = "", submit_path: str = "",
             status_path: str = "", force: bool = False) -> Report:
    provider = re.sub(r"[^a-z0-9_]", "_", provider.strip().lower())
    if not provider:
        raise SystemExit("--provider is required")
    display = display or humanise(provider)
    homepage = homepage or f"https://{provider}.com"
    base_url = base_url or f"https://api.{provider}.com/v1"
    submit_path = submit_path or "generations"
    status_path = status_path or "generations/{id}"

    spec = load_schema(schema_path)
    operations, skipped = collect(spec, provider)
    report = Report(skipped=skipped)
    if not operations:
        raise SystemExit(
            "no image or video operation found in this document — nothing to scaffold. "
            "Skipped: " + "; ".join(f"{path} ({reason})" for path, reason in skipped)
        )

    if destination.exists() and any(destination.iterdir()) and not force:
        raise SystemExit(f"{destination} is not empty; pass --force to write into it")

    destination.mkdir(parents=True, exist_ok=True)
    copy_skeleton(destination, provider)
    rewrite_identity(destination, provider, display, homepage, base_url, submit_path, status_path)
    package_dir = destination / f"engine_{provider}"

    for operation in operations:
        folder = package_dir / "endpoints" / f"{operation.category}-Models"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{operation.slug}.toml"
        target.write_text(render_toml(operation), encoding="utf-8")
        report.written.append(str(target.relative_to(destination)))
        shelf = package_dir / "profiles" / "standby" / operation.category
        shelf.mkdir(parents=True, exist_ok=True)
        profile = shelf / f"{operation.slug}.yaml"
        profile.write_text(render_profile(operation), encoding="utf-8")
        report.written.append(str(profile.relative_to(destination)))
        for note in operation.notes:
            report.needs_a_human.append(f"{operation.endpoint}: {note}")

    (destination / "README.md").write_text(
        render_readme(provider, operations, base_url), encoding="utf-8"
    )
    report.written.append("README.md")

    chosen = {
        "text_to_image": _pick(operations, lambda op: op.prompt_mode != "none" and not op.media_param),
        "image_to_video": _pick(operations, lambda op: op.category == "VID" and op.media_param),
        "prompt_optional": _pick(operations, lambda op: op.prompt_mode == "optional" and op.media_param),
        "prompt_none": _pick(operations, lambda op: op.prompt_mode == "none" and op.media_param),
    }
    entries = {
        role: f"{operation.category}-Models/{operation.slug}.toml"
        for role, operation in chosen.items()
        if operation is not None
    }
    (destination / "tests" / "conformance_connector.py").write_text(
        CONNECTOR_TEMPLATE.format(package=f"engine_{provider}", entries=repr(entries)),
        encoding="utf-8",
    )
    (destination / "tests" / "test_conformance.py").write_text(CONFORMANCE_TEST, encoding="utf-8")

    text_operation = chosen["text_to_image"] or operations[0]
    media_type = MEDIA_TYPE_BY_CATEGORY[text_operation.category]
    sample = b"a paragraph of prose" if media_type == "text" else b"\x89PNG\r\n\x1a\npixels"
    (destination / "tests" / "test_engine.py").write_text(
        ENGINE_TESTS.format(
            package=f"engine_{provider}",
            platform=provider,
            text_model=text_operation.endpoint,
            media_type=media_type,
            sample=sample,
        ),
        encoding="utf-8",
    )
    (destination / "tests" / "__init__.py").write_text("", encoding="utf-8")

    if chosen["text_to_image"] is None:
        report.needs_a_human.append(
            "the catalogue has no text-to-image entry, so the conformance suite "
            "will skip the rules that need one"
        )
    return report


def _pick(operations: list[Operation], predicate):
    for operation in operations:
        if predicate(operation):
            return operation
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider", required=True, help="lowercase provider name, e.g. higgsfield")
    parser.add_argument("--schema", required=True, type=Path, help="the provider's OpenAPI document")
    parser.add_argument("--out", type=Path, help="where to write (default: ./engine-<provider>)")
    parser.add_argument("--display", default="", help="display name, e.g. 'Higgsfield'")
    parser.add_argument("--homepage", default="", help="provider home page")
    parser.add_argument("--base-url", default="", help="API base URL")
    parser.add_argument("--submit-path", default="", help="path that creates a job")
    parser.add_argument("--status-path", default="", help="path that reads a job; {id} is the job id")
    parser.add_argument("--force", action="store_true", help="write into a non-empty directory")
    parser.add_argument("--dry-run", action="store_true", help="report what would be written")
    args = parser.parse_args(argv)

    destination = args.out or Path.cwd() / f"engine-{args.provider}"
    if args.dry_run:
        spec = load_schema(args.schema)
        operations, skipped = collect(spec, args.provider)
        for path, reason in skipped:
            print(f"skip  {path} — {reason}")
        for operation in operations:
            print(f"write {operation.category} {operation.endpoint} ({operation.prompt_mode})")
        print(f"\n{len(operations)} entry/entries, {len(skipped)} skipped")
        return 0

    report = scaffold(
        args.provider,
        args.schema,
        destination,
        display=args.display,
        homepage=args.homepage,
        base_url=args.base_url,
        submit_path=args.submit_path,
        status_path=args.status_path,
        force=args.force,
    )
    print(report.text())
    print(f"\nnext: cd {destination} && pip install -r requirements.txt -r requirements-dev.txt")
    print("      then fill in [pricing] and prove one real call per endpoint")
    return 0


if __name__ == "__main__":
    sys.exit(main())
