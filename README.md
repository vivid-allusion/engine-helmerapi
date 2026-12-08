# engine-helmerapi

The Helmer API as a generator in Helmer: it runs on the one Helmer key
(`HELMER_API_KEY`) through Helmer's own generation service (`docs/contracts.md` v0.3 §3 in
helmer-gateway). Built from `engine-template`.

- **One address.** The base URL comes from the profile (`base_url`) and is
  refused before any request unless it is `https` and its host is in
  `hosts.ALLOWED_HOSTS` (working names; the Owner picks the final ones).
- **No redirects.** A redirect is refused, for JSON calls and downloads alike,
  so the key never goes to another address.
- **No double charge.** Each file is one `POST /generations` with
  `Idempotency-Key` = SHA-256 of the run id, the source path and the profile's
  `rerun` count. A network retry, a timeout included, reuses the key; only a
  person's deliberate re-run raises `rerun`.
- **Results.** Polls with `?wait=20`, downloads each output with the key, and
  puts `generation_id`, `model`, `charged_credits` and `timings` in
  `OutputFile.metadata`.
- **No POSIX-only calls**: it runs on Windows.

Reference-file uploads, the error vocabulary and model-list generation from the
server are later rows.

## What is in it

```
engine_helmerapi/
├── engine.py          validate → per file → submit → poll → download → result
├── datatypes.py       InputFile, OutputFile, ProgressEvent, EngineError
├── hosts.py           the gateway hosts the engine will call
├── metadata.py        identity constants, standard library only
├── catalog.py         endpoint TOMLs + status.json, with a safe fallback
├── transport.py       one JSON client, one downloader, one error vocabulary
├── tasks.py           submit, poll, collect for asynchronous providers
├── payloads.py        profile + catalogue + input file → request body
├── outputs.py         naming, extension from the real bytes, atomic write
├── runner.py          bounded parallel batches
└── endpoints/         one TOML per model: IMG and VID in scope
```

## Start a new engine

```
python new_engine.py --provider acme --schema acme-openapi.json \
    --display "Acme" --homepage https://acme.example \
    --base-url https://api.acme.example/v1 \
    --submit-path generations --status-path 'generations/{id}'
```

It writes the renamed skeleton, one catalogue entry and one standby profile per
image or video operation, a connector for the conformance suite, and a report
of every operation it refused to guess. It never invents a price or a model,
and it never carries a chat, embedding or speech operation.

## What a provider adapter has to change

Only the three constants at the top of `engine.py`:

```python
SUBMIT_PATH = "predictions"        # the call that creates a job
STATUS_PATH = "predictions/{id}"   # the call that reads it
BASE_URL = ...                     # in the class, or from the profile
```

…plus, when the provider's wire differs (a different envelope, a different
terminal state, a required header), `tasks.py` and `transport.py`. Those two
files are the only place where wire knowledge belongs.

## Tests

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

Two suites run together:

- `tests/test_engine.py` — this engine's own behaviour, provider faked;
- `tests/test_conformance.py` — the shared suite
  (`vivid-allusion/engine-conformance`), one test per rule, no network.

## Rules this skeleton follows deliberately

- **Nothing is a success unless a file was written.** A "succeeded" job with no
  assets is an error.
- **An undeclared parameter is dropped and warned about**, never sent: the
  provider rejects the whole request otherwise.
- **Media goes where the catalogue says.** A model that declares no media
  input refuses media loudly; a single-URL key given two URLs refuses rather
  than dropping one.
- **A fatal error stops the batch.** A bad key means every remaining file fails
  the same way, so spending on them is pointless.
- **A job that never finishes fails within the budget**, naming the job.
- **The extension comes from the bytes**, and a file is written under a hidden
  `.part` name and renamed only when complete.

## Scope

Four generation categories: `IMG`, `VID`, `LLM`, `AUD` (`engine-mgmt/SCOPE.md`).
A model is carried in the category of what it produces, so a chat model that
reads images is `LLM`. Transcription, embeddings and moderation are not
generation and are not carried. An engine carries the categories its provider
serves — absent is fine, wrong is not.
