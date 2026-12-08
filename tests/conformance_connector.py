"""The four answers the conformance suite needs from this engine.

Everything here is test scaffolding, never product code: the fake client is the
only place a provider call is intercepted, and it records exactly what the
engine sent so the suite can assert on it.
"""

from __future__ import annotations

from engine_conformance import Behaviours, Call, Connector, Provider


class VividAllusionConnector(Connector):
    package = "engine_vividallusion"

    #: The seed has one model shape: a required prompt and no media. The other
    #: roles are absent, so the rules that need them skip with that reason.
    entries = {"text_to_image": "IMG-Models/va-google-nano-banana-2.1.toml"}

    #: The engine talks to the gateway over urllib, so there is no vendor
    #: library to keep out of the import path.
    provider_modules = ()

    def install(self, monkeypatch, behaviours: Behaviours) -> Provider:
        provider = Provider()
        state = {"submit": list(behaviours.submit_errors), "polls": 0}

        class FakeClient:
            def request_json(self, method, path, payload=None, *, headers=None, params=None):
                if method == "POST":
                    assert headers and headers.get("Idempotency-Key"), "a job needs its Idempotency-Key"
                    flat = {**payload["params"], **{k: payload[k] for k in ("prompt",) if k in payload}}
                    provider.calls.append(Call(kind="submit", payload=flat, path=path))
                    if behaviours.submit_error is not None:
                        raise behaviours.submit_error
                    if state["submit"]:
                        raise state["submit"].pop(0)
                    return {"id": "gen_1", "status": "queued"}

                provider.calls.append(Call(kind="poll", path=path))
                if behaviours.poll_error is not None:
                    raise behaviours.poll_error
                statuses = behaviours.poll_statuses
                index = min(state["polls"], len(statuses) - 1)
                state["polls"] += 1
                status = statuses[index]
                record = {"id": "gen_1", "status": status}
                if status == "succeeded":
                    record["outputs"] = [{"url": url} for url in behaviours.result_urls]
                return record

            def download(self, url):
                provider.downloads.append(url)
                provider.calls.append(Call(kind="download", url=url))
                if behaviours.download_error is not None:
                    raise behaviours.download_error
                return behaviours.result_bytes

        fake = FakeClient()
        monkeypatch.setattr(self.engine_class(), "_client", lambda _self: fake)
        return provider
