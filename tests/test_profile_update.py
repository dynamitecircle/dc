"""profile-update — explicit, validated field map (fixes the strict-schema 400s)."""

from __future__ import annotations
import pytest

import dc


def _fields(args):
    _pos, kw = dc._DCCore._parse_profile_patch(args)
    return kw["fields"]


def test_correct_api_field_names():
    assert _fields(["--businessDescription=We build things", "--headline=CEO"]) == {
        "businessDescription": "We build things",
        "headline":            "CEO",
    }


def test_formal_business_names_accepted():
    # v2.0: the formal names are canonical and map to themselves (the old
    # bizDesc/businessUrl/industry aliases were removed).
    assert _fields(["--businessDescription=x", "--businessWebsite=https://a.com", "--businessIndustry=Software"]) == {
        "businessDescription": "x",
        "businessWebsite":     "https://a.com",
        "businessIndustry":    "Software",
    }


def test_old_field_name_is_rejected():
    # The pre-v2 abbreviations no longer exist; the strict parser rejects them.
    with pytest.raises(dc.UsageError):
        _fields(["--bizDesc=x"])


def test_unknown_field_is_rejected():
    with pytest.raises(dc.UsageError):
        _fields(["--notARealField=x"])


def test_boolean_fields_coerced():
    assert _fields(["--peopleOfInterestIsPrivate=true", "--annualRevenueIsPrivate=false"]) == {
        "peopleOfInterestIsPrivate": True,
        "annualRevenueIsPrivate":    False,
    }


def test_bad_boolean_value_rejected():
    with pytest.raises(dc.UsageError):
        _fields(["--peopleOfInterestIsPrivate=maybe"])


def test_new_social_fields_accepted():
    assert _fields([
        "--bluesky=jane.bsky.social", "--threads=janedoe", "--substack=janedoe",
        "--tiktok=janedoe", "--youtube=janedoe",
    ]) == {
        "bluesky":  "jane.bsky.social",
        "threads":  "janedoe",
        "substack": "janedoe",
        "tiktok":   "janedoe",
        "youtube":  "janedoe",
    }


def test_every_declared_field_is_accepted():
    for name in dc._DCCore._PROFILE_FIELDS:
        value = "true" if name in dc._DCCore._PROFILE_BOOL_FIELDS else "x"
        assert name in _fields([f"--{name}={value}"])


def test_mcp_schema_matches_parser_field_set(command_args):
    # The guard that would have caught `businessDescription`: the MCP schema
    # must expose exactly the fields the parser accepts — no more, no less.
    assert set(command_args("profile-update")) == set(dc._DCCore._PROFILE_FIELDS)


def test_parser_fields_match_pinned_patch_profile_schema():
    # The client must accept exactly the fields the pinned PATCH /profile contract documents.
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = json.loads((root / "contracts" / "openapi.json").read_text())
    schema = spec["paths"]["/profile"]["patch"]["requestBody"]["content"]["application/json"]["schema"]
    documented = set(schema["properties"])
    assert set(dc._DCCore._PROFILE_FIELDS) == documented

    ts = (root / "ts" / "src" / "types.ts").read_text()
    body = ts.split("export interface ProfileUpdateInput {", 1)[1].split("}", 1)[0]
    ts_fields = set(re.findall(r"^\s*(\w+)\?:", body, re.M))
    assert ts_fields == documented


def test_no_catch_all_accept_extras(command_args):
    assert "_accept_extras" not in command_args("profile-update")
