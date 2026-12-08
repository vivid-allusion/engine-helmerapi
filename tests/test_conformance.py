"""The conformance gate: every rule in the shared suite, against this engine.

The suite owns every assertion; this file only says which connector to use.
Six lines, and a new rule arrives with a new version of engine-conformance —
no change here.

A rule that needs a model shape this catalogue does not carry is reported as
skipped with its reason, never silently passed.

Run it with the engine's own requirements installed (CI installs
requirements.txt and requirements-dev.txt first).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine_conformance import NotApplicable, RULE_IDS, check  # noqa: E402

from tests.conformance_connector import VividAllusionConnector  # noqa: E402


@pytest.mark.parametrize("rule_id", RULE_IDS)
def test_conformance(rule_id, tmp_path, monkeypatch):
    try:
        check(rule_id, VividAllusionConnector(), tmp_path, monkeypatch)
    except NotApplicable as exc:
        pytest.skip(str(exc))
