"""Engine orchestration: the batch loop, error handling, saving, progress.

Every provider call is faked — no network, no key, no spend. The fake records
the exact trip, so the wire contract (paths, bodies, headers) is asserted
rather than assumed.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine_template import Engine, EngineError, InputFile  # noqa: E402
from engine_template import engine as engine_module  # noqa: E402
from engine_template.transport import ProviderError  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"pixels"

T2I = "template/text-to-image"
I2V = "template/image-to-video"
UPSCALE = "template/upscale"


def accepted(job_id="job_1"):
    return {"id": job_id, "status": "starting"}


def succeeded(url="https://cdn.template.invalid/out.png"):
    return {"id": "job_1", "status": "succeeded", "output": url}


class FakeClient:
    def __init__(self, script, payload=PNG):
        self.script = list(script)
        self.payload = payload
        self.calls = []
        self.downloads = []

    def request_json(self, method, path, payload=None, *, headers=None, params=None):
        self.calls.append(
            {"method": method, "path": path, "payload": payload,
             "headers": headers, "params": params}
        )
        if not self.script:
            raise AssertionError(f"unexpected extra request: {method} {path}")
        response = self.script.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def download(self, url):
        self.downloads.append(url)
        return self.payload


def make_engine(tmp_path, monkeypatch, client, **profile):
    monkeypatch.setattr(Engine, "_client", lambda self: client)
    base = {
        "platform": "template",
        "endpoint": T2I,
        "media_type": "image",
        "parameters": {},
        "poll_interval": 0,
        "timeout_seconds": 0,
        "retry_on_429": 0,
        "prompt_prefix": "",
        "prompt_suffix": "",
    }
    base.update(profile)
    return Engine(base, tmp_path, api_key="test-key")


def markdown(tmp_path, name="shot.md", prompt="a paper lantern", refs=None,
             references=None, metadata=None):
    path = tmp_path / name
    path.write_text(prompt + "\n")
    return InputFile(
        path=path,
        prompt=prompt,
        reference_urls=list(refs or []),
        references=dict(references or {}),
        metadata=dict(metadata or {}),
    )


def test_happy_path_saves_the_result_and_records_the_payload(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, parameters={"aspect_ratio": "16:9"})
    events = []
    engine._on_progress = events.append

    results = engine.run([markdown(tmp_path)])

    assert [r.status for r in results] == ["ok"]
    assert results[0].path.read_bytes() == PNG
    assert results[0].metadata["api_payload"] == {
        "aspect_ratio": "16:9",
        "prompt": "a paper lantern",
    }
    assert [call["path"] for call in client.calls] == ["predictions", "predictions/job_1"]
    assert client.downloads == ["https://cdn.template.invalid/out.png"]
    assert any(event.message.startswith("[1/1] 📡") for event in events)


def test_the_prefix_and_suffix_are_applied_in_order(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(
        tmp_path, monkeypatch, client, prompt_prefix="style: ", prompt_suffix=", sharp"
    )
    engine.run([markdown(tmp_path)])
    assert client.calls[0]["payload"]["prompt"] == "style: a paper lantern, sharp"


def test_an_empty_prompt_fails_before_any_call(tmp_path, monkeypatch):
    client = FakeClient([])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path, prompt="")])
    assert results[0].status == "error"
    assert "Empty prompt" in results[0].error_msg
    assert results[0].expected_path is not None
    assert client.calls == []


def test_media_routes_to_the_declared_key_and_named_slot(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded("https://cdn.template.invalid/out.mp4")], payload=MP4)
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=I2V, media_type="video")
    item = markdown(
        tmp_path,
        refs=["https://cdn.template.invalid/first.png"],
        references={"last_image_url": ["https://cdn.template.invalid/last.png"]},
    )
    results = engine.run([item])
    body = client.calls[0]["payload"]
    assert body["image_url"] == "https://cdn.template.invalid/first.png"
    assert body["last_image_url"] == "https://cdn.template.invalid/last.png"
    assert results[0].path.suffix == ".mp4"


def test_an_array_media_key_carries_the_whole_list(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    engine.run([markdown(tmp_path, prompt="", refs=["https://a/1.png", "https://a/2.png"])])
    assert client.calls[0]["payload"]["image_urls"] == ["https://a/1.png", "https://a/2.png"]


def test_a_single_url_key_with_two_urls_refuses_loudly(tmp_path, monkeypatch):
    client = FakeClient([])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=I2V, media_type="video")
    results = engine.run([markdown(tmp_path, refs=["https://a/1.png", "https://a/2.png"])])
    assert results[0].status == "error"
    assert "accepts a single media URL" in results[0].error_msg
    assert client.calls == []


def test_a_text_only_model_refuses_media_per_file(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run(
        [markdown(tmp_path, "with-ref.md", refs=["https://a/1.png"]), markdown(tmp_path, "clean.md")]
    )
    assert results[0].status == "error"
    assert "takes no media input" in results[0].error_msg
    assert results[1].status == "ok"


def test_a_promptless_model_gets_no_prompt_key(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    engine.run([markdown(tmp_path, prompt="ignored", refs=["https://a/1.png"])])
    assert "prompt" not in client.calls[0]["payload"]


def test_an_undeclared_parameter_is_dropped_and_warned(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, parameters={"fps": 24})
    events = []
    engine._on_progress = events.append
    engine.run([markdown(tmp_path)])
    assert "fps" not in client.calls[0]["payload"]
    assert any("does not declare 'fps'" in event.message for event in events)


def test_unset_parameters_are_omitted_not_sent_blank(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(
        tmp_path, monkeypatch, client, parameters={"aspect_ratio": "", "num_outputs": 2}
    )
    engine.run([markdown(tmp_path)])
    body = client.calls[0]["payload"]
    assert "aspect_ratio" not in body
    assert body["num_outputs"] == 2


def test_scalars_are_coerced_to_the_declared_type(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, parameters={"num_outputs": "3"})
    engine.run([markdown(tmp_path)])
    assert client.calls[0]["payload"]["num_outputs"] == 3


def test_a_success_with_no_output_is_an_error(tmp_path, monkeypatch):
    client = FakeClient([accepted(), {"id": "job_1", "status": "succeeded", "output": None}])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path)])
    assert results[0].status == "error"
    assert "No output returned" in results[0].error_msg


def test_a_failed_job_reports_its_reason(tmp_path, monkeypatch):
    client = FakeClient([accepted(), {"id": "job_1", "status": "failed", "error": "declined"}])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path)])
    assert results[0].status == "error"
    assert "declined" in results[0].error_msg


def test_a_fatal_error_aborts_the_batch(tmp_path, monkeypatch):
    client = FakeClient([ProviderError(401, "bad key")])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path, "a.md"), markdown(tmp_path, "b.md")])
    assert len(results) == 1
    assert results[0].status == "error"
    assert len(client.calls) == 1


def test_the_circuit_breaker_stops_a_run_of_temporary_failures(tmp_path, monkeypatch):
    client = FakeClient([ProviderError(429, "slow down")] * 4)
    engine = make_engine(tmp_path, monkeypatch, client, circuit_breaker_max=2)
    results = engine.run([markdown(tmp_path, f"{i}.md") for i in range(4)])
    assert len(results) == 2
    assert all(result.status == "error" for result in results)


def test_relative_dir_places_the_output(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path, metadata={"relative_dir": "scenes"})])
    assert results[0].path.parent == tmp_path / "scenes"


def test_several_outputs_get_their_own_names(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded(["https://a/1.png", "https://a/2.png"])])
    engine = make_engine(tmp_path, monkeypatch, client)
    results = engine.run([markdown(tmp_path)])
    assert len(results) == 2
    assert {r.path.suffix for r in results} == {".png"}
    assert len({r.path.name for r in results}) == 2


def test_a_missing_key_is_a_preflight_error(tmp_path, monkeypatch):
    engine = Engine({"endpoint": T2I, "parameters": {}}, tmp_path)
    with pytest.raises(EngineError, match="TEMPLATE_API_KEY"):
        engine.run([markdown(tmp_path)])


def test_a_missing_endpoint_is_a_preflight_error(tmp_path):
    engine = Engine({"parameters": {}}, tmp_path, api_key="test-key")
    with pytest.raises(EngineError, match="endpoint"):
        engine.run([markdown(tmp_path)])


def test_a_bad_concurrency_is_a_preflight_error(tmp_path):
    engine = Engine({"endpoint": T2I, "concurrency": 0}, tmp_path, api_key="test-key")
    with pytest.raises(EngineError, match="concurrency"):
        engine.run([markdown(tmp_path)])


def test_a_parallel_run_matches_a_serial_one(tmp_path, monkeypatch):
    def build(concurrency, root):
        root.mkdir(parents=True, exist_ok=True)
        client = FakeClient(
            [accepted(), succeeded("https://a/1.png")] * 3
        )
        engine = make_engine(root, monkeypatch, client, concurrency=concurrency)
        return engine.run([markdown(root, f"{i}.md", prompt=f"p{i}") for i in range(3)])

    serial = build(1, tmp_path / "serial")
    parallel = build(3, tmp_path / "parallel")
    assert [r.status for r in serial] == [r.status for r in parallel] == ["ok"] * 3


def test_the_standby_shelf_filters_by_media_type():
    from engine_template import list_standby_profiles

    image = list_standby_profiles("IMG")
    video = list_standby_profiles("VID")
    assert image and video
    assert all(path.parent.name == "IMG" for path in image)
    assert all(path.parent.name == "VID" for path in video)
    assert list_standby_profiles("nope") == []
