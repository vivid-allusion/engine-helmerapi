"""The scaffolder: a provider's document in, a conforming engine out.

The last test is the one that matters: it runs the generated repository through
the shared conformance suite. A scaffolder that produces something which does
not pass the gate is a machine for making work.
"""

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import new_engine  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "acme-openapi.json"


def scaffold(tmp_path, **overrides):
    destination = tmp_path / "engine-acme"
    arguments = dict(
        provider="acme",
        schema_path=FIXTURE,
        destination=destination,
        display="Acme",
        homepage="https://acme.example",
        base_url="https://api.acme.example/v1",
        submit_path="generations",
        status_path="generations/{id}",
    )
    arguments.update(overrides)
    report = new_engine.scaffold(**arguments)
    return destination, report


def test_the_scope_rule_decides_what_is_carried(tmp_path):
    _, report = scaffold(tmp_path)
    skipped = {path: reason for path, reason in report.skipped}
    assert "POST /v1/embeddings" in skipped
    assert "SCOPE.md" in skipped["POST /v1/embeddings"]
    assert "POST /v1/widgets" in skipped
    assert "cannot tell" in skipped["POST /v1/widgets"]


def test_it_writes_one_entry_and_one_profile_per_operation(tmp_path):
    destination, report = scaffold(tmp_path)
    package = destination / "engine_acme"
    image_entries = sorted(path.name for path in (package / "endpoints" / "IMG-Models").glob("*.toml"))
    video_entries = sorted(path.name for path in (package / "endpoints" / "VID-Models").glob("*.toml"))
    assert image_entries == ["text-to-image.toml", "upscale.toml"]
    assert video_entries == ["image-to-video.toml"]
    assert (package / "profiles" / "standby" / "IMG" / "text-to-image.yaml").is_file()
    assert (package / "profiles" / "standby" / "VID" / "image-to-video.yaml").is_file()
    assert any("callback_url" in note for note in report.needs_a_human)


def test_the_identity_is_renamed_everywhere(tmp_path):
    destination, _ = scaffold(tmp_path)
    metadata = (destination / "engine_acme" / "metadata.py").read_text()
    assert 'PLATFORM = "acme"' in metadata
    assert 'PROVIDER_NAME = "Acme"' in metadata
    assert "ACME_API_KEY" in metadata
    engine_source = (destination / "engine_acme" / "engine.py").read_text()
    assert 'SUBMIT_PATH = "generations"' in engine_source
    assert 'STATUS_PATH = "generations/{id}"' in engine_source
    assert "https://api.acme.example/v1" in engine_source
    assert "engine_vividallusion" not in engine_source


def test_the_entry_carries_what_the_document_says(tmp_path):
    destination, _ = scaffold(tmp_path)
    text = (destination / "engine_acme" / "endpoints" / "IMG-Models" / "text-to-image.toml").read_text()
    assert 'category = "IMG"' in text
    assert 'prompt = "required"' in text
    assert 'type = "select"' in text
    assert 'value = "16:9"' in text
    assert "min = 1" in text and "max = 4" in text
    assert "base_cost" not in text, "a price must never be invented"
    assert "unset" in text

    video = (destination / "engine_acme" / "endpoints" / "VID-Models" / "image-to-video.toml").read_text()
    assert 'image_url_param = "image_url"' in video
    assert 'slots = ["last_image_url"]' in video
    assert 'duration_param_name = "duration_seconds"' in video

    upscale = (destination / "engine_acme" / "endpoints" / "IMG-Models" / "upscale.toml").read_text()
    assert 'prompt = "none"' in upscale
    assert 'media_lists = ["image_urls"]' in upscale


def test_it_refuses_to_overwrite_a_non_empty_directory(tmp_path):
    destination, _ = scaffold(tmp_path)
    with pytest.raises(SystemExit, match="--force"):
        scaffold(tmp_path)
    assert (destination / "engine_acme").is_dir()


def test_it_refuses_a_document_with_nothing_in_scope(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text(
        '{"openapi": "3.0.3", "paths": {"/v1/embeddings": {"post": {"summary": "Create embeddings"}}}}'
    )
    with pytest.raises(SystemExit, match="nothing to scaffold"):
        new_engine.scaffold(provider="acme", schema_path=empty, destination=tmp_path / "out")


def test_a_chat_operation_is_carried_as_an_llm(tmp_path):
    """A chat model is in scope now: the family is LLM, the kind is text."""
    document = tmp_path / "chat.json"
    document.write_text(
        '{"openapi": "3.0.3", "paths": {"/v1/chat/completions": {"post": {"summary": "Chat",'
        ' "requestBody": {"content": {"application/json": {"schema": {"type": "object",'
        ' "required": ["prompt"], "properties": {"prompt": {"type": "string"},'
        ' "temperature": {"type": "number", "default": 0.7}}}}}}}}}}'
    )
    destination = tmp_path / "engine-chat"
    new_engine.scaffold(provider="chat", schema_path=document, destination=destination)
    entry = destination / "engine_chat" / "endpoints" / "LLM-Models" / "completions.toml"
    text = entry.read_text()
    assert 'category = "LLM"' in text
    assert 'kind = "text"' in text
    profile = (destination / "engine_chat" / "profiles" / "standby" / "LLM" / "completions.yaml")
    assert "media_type: text" in profile.read_text()


def test_the_generated_engine_passes_the_conformance_suite(tmp_path):
    """The end-to-end proof: a document in, a conforming engine out."""
    from engine_conformance import run_conformance

    destination, _ = scaffold(tmp_path)
    sys.path.insert(0, str(destination))
    connector_file = destination / "tests" / "conformance_connector.py"
    spec = importlib.util.spec_from_file_location("generated_connector", connector_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    report = run_conformance(module.Connector())
    assert report.ok, report.summary()
    assert set(report.not_applicable) == {"B04"}, (
        "only the optional-prompt rule should not apply to this document: "
        + str(report.not_applicable)
    )
