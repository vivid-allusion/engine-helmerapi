"""Engine orchestration: the batch loop, error handling, saving, progress.

Every provider call is faked — no network, no key, no spend. The fake records
the exact trip, so the wire contract (paths, bodies, headers) is asserted
rather than assumed.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine_helmerapi import Engine, EngineError, InputFile  # noqa: E402
from engine_helmerapi import engine as engine_module  # noqa: E402
from engine_helmerapi.catalog import Catalog, EndpointSpec, load_catalog  # noqa: E402
from engine_helmerapi.transport import ProviderError  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"pixels"

T2I = "helmer/google/nano-banana-2.1"

# The seed catalogue has one model shape. The payload builder still has to
# handle the others, so these stand in for them without being catalogue entries.
TYPED = "test/typed"
I2V = "test/image-to-video"
UPSCALE = "test/upscale"
STAND_INS = [
    EndpointSpec(
        id=TYPED, model=TYPED, kind="image",
        params={
            "aspect_ratio": {"type": "select"},
            "num_outputs": {"type": "integer"},
        },
    ),
    EndpointSpec(
        id=I2V, model=I2V, kind="video", image_url_param="image_url", slots=("last_image_url",),
    ),
    EndpointSpec(
        id=UPSCALE, model=UPSCALE, kind="image", prompt_mode="none",
        image_url_param="image_urls", media_lists=("image_urls",),
    ),
]


def accepted(job_id="gen_1"):
    return {"id": job_id, "status": "queued"}


def succeeded(url="/v1/generations/gen_1/outputs/0"):
    urls = [url] if isinstance(url, str) else url
    return {
        "id": "gen_1",
        "status": "succeeded",
        "outputs": [{"url": u} for u in urls],
        "cost": {"charged_credits": 33600},
        "created_at": "2026-12-08T05:00:00Z",
    }


class FakeClient:
    def __init__(self, script, payload=PNG):
        self.script = list(script)
        self.payload = payload
        self.calls = []
        self.downloads = []
        self.uploads = []
        self.upload_script = []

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

    def upload(self, path, data):
        self.uploads.append({"path": path, "data": data})
        response = self.upload_script.pop(0) if self.upload_script else {"input_id": f"in_{len(self.uploads)}"}
        if isinstance(response, Exception):
            raise response
        return response

    def download(self, url):
        self.downloads.append(url)
        return self.payload


def make_engine(tmp_path, monkeypatch, client, **profile):
    monkeypatch.setattr(Engine, "_client", lambda self: client)
    base = {
        "platform": "helmerapi",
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
    engine = Engine(base, tmp_path, api_key="test-key")
    engine._catalog = Catalog({spec.model: spec for spec in [*load_catalog().specs(), *STAND_INS]})
    return engine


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
    engine = make_engine(tmp_path, monkeypatch, client, parameters={"size": "2k"})
    events = []
    engine._on_progress = events.append

    results = engine.run([markdown(tmp_path)])

    assert [r.status for r in results] == ["ok"]
    assert results[0].path.read_bytes() == PNG
    metadata = results[0].metadata
    assert metadata["api_payload"] == {"size": "2k", "prompt": "a paper lantern"}
    assert metadata["generation_id"] == "gen_1"
    assert metadata["model"] == T2I
    assert metadata["charged_credits"] == 33600
    assert metadata["timings"]["created_at"] == "2026-12-08T05:00:00Z"
    assert "elapsed_seconds" in metadata["timings"]
    assert [call["path"] for call in client.calls] == ["generations", "generations/gen_1"]
    assert client.calls[0]["payload"] == {
        "model": T2I,
        "prompt": "a paper lantern",
        "params": {"size": "2k"},
        "inputs": [],
        "client_ref": str(tmp_path / "shot.md"),
    }
    assert client.calls[1]["params"] == {"wait": "20"}
    assert client.downloads == ["/v1/generations/gen_1/outputs/0"]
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


def ref_file(tmp_path, name, data=PNG):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_media_routes_to_the_declared_key_and_named_slot(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded("/v1/generations/gen_1/outputs/0")], payload=MP4)
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=I2V, media_type="video")
    item = markdown(
        tmp_path,
        refs=[ref_file(tmp_path, "first.png", b"first")],
        references={"last_image_url": [ref_file(tmp_path, "last.png", b"last")]},
    )
    results = engine.run([item])
    body = client.calls[0]["payload"]
    assert "image_url" not in body["params"] and "last_image_url" not in body["params"]
    assert body["inputs"] == [
        {"slot": "image_url", "input_id": "in_1"},
        {"slot": "last_image_url", "input_id": "in_2"},
    ]
    assert [u["data"] for u in client.uploads] == [b"first", b"last"]
    assert client.uploads[0]["path"] == "generations/inputs"
    assert results[0].path.suffix == ".mp4"


def test_an_array_media_key_carries_the_whole_list(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    refs = [ref_file(tmp_path, "1.png", b"1"), ref_file(tmp_path, "2.png", b"2")]
    engine.run([markdown(tmp_path, prompt="", refs=refs)])
    assert client.calls[0]["payload"]["inputs"] == [
        {"slot": "image_urls", "input_id": "in_1"},
        {"slot": "image_urls", "input_id": "in_2"},
    ]


def test_a_file_shared_by_several_jobs_is_uploaded_once(tmp_path, monkeypatch):
    client = FakeClient([accepted("gen_1"), succeeded(), accepted("gen_2"), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    ref = ref_file(tmp_path, "shared.png")
    engine.run([markdown(tmp_path, "a.md", refs=[ref]), markdown(tmp_path, "b.md", refs=[ref])])
    assert len(client.uploads) == 1
    posted = [c["payload"] for c in client.calls if c["method"] == "POST"]
    assert [p["inputs"] for p in posted] == [[{"slot": "image_urls", "input_id": "in_1"}]] * 2


def test_a_web_address_reference_errors_that_job_and_goes_nowhere(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    results = engine.run([
        markdown(tmp_path, "web.md", refs=["https://example.com/x.png"]),
        markdown(tmp_path, "ok.md", refs=[ref_file(tmp_path, "r.png")]),
    ])
    assert [r.status for r in results] == ["error", "ok"]
    assert "web address" in results[0].error_msg
    assert len(client.uploads) == 1


def test_a_413_names_the_file_and_the_next_job_runs(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    client.upload_script = [ProviderError(413, "Pictures may be at most 20 MB.")]
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    results = engine.run([
        markdown(tmp_path, "big.md", refs=[ref_file(tmp_path, "huge.png")]),
        markdown(tmp_path, "next.md", refs=[ref_file(tmp_path, "small.png")]),
    ])
    assert [r.status for r in results] == ["error", "ok"]
    assert "huge.png" in results[0].error_msg and "20 MB" in results[0].error_msg


def test_a_422_on_upload_errors_that_job_with_the_reason(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    client.upload_script = [ProviderError(422, "This file type is not accepted: GIF.")]
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    results = engine.run([
        markdown(tmp_path, "gif.md", refs=[ref_file(tmp_path, "a.gif")]),
        markdown(tmp_path, "next.md", refs=[ref_file(tmp_path, "b.png")]),
    ])
    assert [r.status for r in results] == ["error", "ok"]
    assert "not accepted: GIF" in results[0].error_msg


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_on_upload_stops_the_run(tmp_path, monkeypatch, status):
    client = FakeClient([])
    client.upload_script = [ProviderError(status, "This Helmer key is not accepted.")]
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    results = engine.run([
        markdown(tmp_path, f"{n}.md", refs=[ref_file(tmp_path, f"{n}.png", bytes([n]))]) for n in (1, 2)
    ])
    assert [r.status for r in results] == ["error"]
    assert "not accepted" in results[0].error_msg
    assert len(client.uploads) == 1 and client.calls == []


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
        [markdown(tmp_path, "with-ref.md", refs=[ref_file(tmp_path, "1.png")]), markdown(tmp_path, "clean.md")]
    )
    assert results[0].status == "error"
    assert "takes no media input" in results[0].error_msg
    assert results[1].status == "ok"


def test_a_promptless_model_gets_no_prompt_key(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=UPSCALE)
    engine.run([markdown(tmp_path, prompt="ignored", refs=[ref_file(tmp_path, "1.png")])])
    assert "prompt" not in client.calls[0]["payload"]["params"]


def test_an_undeclared_parameter_is_dropped_and_warned(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, parameters={"fps": 24})
    events = []
    engine._on_progress = events.append
    engine.run([markdown(tmp_path)])
    assert "fps" not in client.calls[0]["payload"]["params"]
    assert any("does not declare 'fps'" in event.message for event in events)


def test_unset_parameters_are_omitted_not_sent_blank(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(
        tmp_path, monkeypatch, client, endpoint=TYPED, parameters={"aspect_ratio": "", "num_outputs": 2}
    )
    engine.run([markdown(tmp_path)])
    body = client.calls[0]["payload"]["params"]
    assert "aspect_ratio" not in body
    assert body["num_outputs"] == 2


def test_scalars_are_coerced_to_the_declared_type(tmp_path, monkeypatch):
    client = FakeClient([accepted(), succeeded()])
    engine = make_engine(tmp_path, monkeypatch, client, endpoint=TYPED, parameters={"num_outputs": "3"})
    engine.run([markdown(tmp_path)])
    assert client.calls[0]["payload"]["params"]["num_outputs"] == 3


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
    with pytest.raises(EngineError, match="HELMER_API_KEY"):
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


def test_no_standby_profile_ships():
    from engine_helmerapi import list_standby_profiles

    assert list_standby_profiles() == []


def test_an_address_off_the_list_is_refused_before_any_call(tmp_path, monkeypatch):
    client = FakeClient([])
    for base_url in ("https://evil.example/v1", "http://pay.helmer.sh/v1"):
        engine = make_engine(tmp_path, monkeypatch, client, base_url=base_url)
        with pytest.raises(EngineError, match="Refusing"):
            engine.run([markdown(tmp_path)])
    assert client.calls == []


def test_a_retry_keeps_the_key_and_a_rerun_changes_it(tmp_path, monkeypatch):
    def key_of(**profile):
        client = FakeClient([accepted(), succeeded()])
        engine = make_engine(tmp_path, monkeypatch, client, run_id="run-1", **profile)
        engine.run([markdown(tmp_path)])
        return client.calls[0]["headers"]["Idempotency-Key"]

    assert key_of() == key_of()
    assert key_of() != key_of(rerun=1)
