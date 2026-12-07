# engine-template

The skeleton a new engine starts from. Copy it, rename it, fill the catalogue —
or let `new_engine.py` do all three from the provider's OpenAPI document.

**The property that matters: the template is green out of the box.** Its own
tests pass and the shared conformance suite passes against the built-in
`skeleton` endpoints. A stranger's first run is green before they change
anything, so any red afterwards is their own change, not a broken starting
point.

## What is in it

```
engine_template/
├── engine.py          validate → per file → submit → poll → download → result
├── datatypes.py       InputFile, OutputFile, ProgressEvent, EngineError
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
