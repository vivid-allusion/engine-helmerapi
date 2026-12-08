"""The catalogue: TOML reading, the fallback spec, and status.json.

Status is evidence, so the tests care about three things: a good file is read,
a broken one degrades to experimental without raising, and a model nobody has
called is experimental rather than absent.
"""

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine_helmerapi.catalog import (  # noqa: E402
    CATEGORY_DIRS,
    Catalog,
    EndpointSpec,
    fallback_spec,
    load_catalog,
)

PACKAGE = Path(__file__).resolve().parent.parent / "engine_helmerapi"


def copy_catalogue(tmp_path):
    """A private copy of endpoints/ plus a writable status.json beside it."""
    root = tmp_path / "endpoints"
    shutil.copytree(PACKAGE / "endpoints", root)
    return root


def write_status(tmp_path, payload):
    (tmp_path / "status.json").write_text(json.dumps(payload), encoding="utf-8")


def test_the_shipped_catalogue_parses():
    catalog = load_catalog()
    assert catalog.models() == ["helmer/google/nano-banana-2.1"]


def test_every_entry_declares_a_category_that_matches_its_folder():
    catalog = load_catalog()
    for spec in catalog.specs():
        assert spec.category in CATEGORY_DIRS
        assert spec.kind in ("image", "video")
        assert spec.prompt_mode in ("required", "optional", "none")


VIDEO = """id = "x-video"
category = "VID"
endpoint = "x/image-to-video"
[general]
kind = "video"
image_url_param = "image_url"
slots = ["last_image_url"]
"""

UPSCALE = """id = "x-upscale"
category = "IMG"
endpoint = "x/upscale"
[general]
kind = "image"
prompt = "none"
image_url_param = "image_urls"
media_lists = ["image_urls"]
"""


def shapes(tmp_path):
    """The shapes the seed catalogue lacks, written as entries to read."""
    for folder, name, text in (("VID-Models", "video", VIDEO), ("IMG-Models", "upscale", UPSCALE)):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / f"{name}.toml").write_text(text, encoding="utf-8")
    return load_catalog(tmp_path)


def test_prompt_modes_are_read_from_the_entry(tmp_path):
    catalog = shapes(tmp_path)
    assert load_catalog().get("helmer/google/nano-banana-2.1").prompt_required
    assert catalog.get("x/upscale").prompt_never
    assert not catalog.get("x/upscale").prompt_required


def test_media_keys_and_slots_are_read_from_the_entry(tmp_path):
    catalog = shapes(tmp_path)
    video = catalog.get("x/image-to-video")
    assert video.image_url_param == "image_url"
    assert video.slots == ("last_image_url",)
    upscale = catalog.get("x/upscale")
    assert upscale.array_media("image_urls")
    assert not upscale.array_media("image_url")


def test_a_model_nobody_has_called_is_experimental():
    catalog = load_catalog()
    assert catalog.status("helmer/google/nano-banana-2.1") == "experimental"


def test_status_json_overrides_the_entry(tmp_path):
    root = copy_catalogue(tmp_path)
    write_status(
        tmp_path,
        {"endpoints": {"helmer/google/nano-banana-2.1": {"status": "proven", "ok": 5, "fail": 0}}},
    )
    catalog = load_catalog(root)
    assert catalog.status("helmer/google/nano-banana-2.1") == "proven"
    assert catalog.status("helmer/google/other-model") == "experimental"


def test_a_plain_string_status_is_accepted(tmp_path):
    root = copy_catalogue(tmp_path)
    write_status(tmp_path, {"endpoints": {"helmer/google/nano-banana-2.1": "beta"}})
    assert load_catalog(root).status("helmer/google/nano-banana-2.1") == "beta"


def test_a_bogus_status_value_is_ignored(tmp_path):
    root = copy_catalogue(tmp_path)
    write_status(tmp_path, {"endpoints": {"helmer/google/nano-banana-2.1": {"status": "amazing"}}})
    assert load_catalog(root).status("helmer/google/nano-banana-2.1") == "experimental"


def test_a_malformed_status_file_degrades_without_raising(tmp_path):
    root = copy_catalogue(tmp_path)
    (tmp_path / "status.json").write_text("{not json", encoding="utf-8")
    catalog = load_catalog(root)
    assert len(catalog) == 1
    assert catalog.status("helmer/google/nano-banana-2.1") == "experimental"


def test_a_status_file_of_the_wrong_shape_degrades(tmp_path):
    root = copy_catalogue(tmp_path)
    write_status(tmp_path, ["not", "a", "mapping"])
    assert load_catalog(root).status("helmer/google/nano-banana-2.1") == "experimental"


def test_a_missing_catalogue_is_empty_not_an_error(tmp_path):
    assert len(load_catalog(tmp_path / "nowhere")) == 0


def test_an_unknown_model_gets_a_fallback_that_guesses_nothing():
    spec = fallback_spec("something-new")
    assert spec.known is False
    assert spec.prompt_mode == "optional"
    assert spec.category == ""
    assert spec.model == "something-new"


def test_an_unknown_model_is_not_in_the_catalogue_but_still_resolves():
    catalog = Catalog()
    spec = catalog.get("mystery/model")
    assert spec.known is False
    assert catalog.status("mystery/model") == "experimental"
    assert "mystery/model" not in catalog


def test_declares_covers_params_prompt_and_media():
    spec = EndpointSpec(
        id="x",
        model="m",
        image_url_param="image_url",
        slots=("last_image_url",),
        params={"resolution": {"type": "select"}},
    )
    assert spec.declares("resolution")
    assert spec.declares("prompt")
    assert spec.declares("image_url")
    assert spec.declares("last_image_url")
    assert not spec.declares("fps")
