"""The same feature is named consistently in navigation, Features and the CLI."""
import json
from pathlib import Path

import pytest
from test_cli_modules import env  # noqa: F401

from spoolwarden import cli


@pytest.mark.parametrize("locale, title", [("en", "Enterprise"), ("de", "Enterprise"), ("ru", "Предприятие")])
def test_enterprise_label_across_features(locale, title):
    path = Path(__file__).resolve().parents[2] / "strings" / f"{locale}.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    assert catalog["nav_enterprise"] == title
    feature = catalog["features_name_enterprise"]
    assert feature == title
    assert title in catalog["features_needs"].format(list=feature)
    for key in ("features_drawer_on", "features_drawer_off"):
        assert title in catalog[key].format(feature=feature)


def test_enterprise_cli_keeps_command_and_title(capsys):
    assert cli.main(["--plain", "features"]) == 0
    assert "Feature: Enterprise\nKey: enterprise\n" in capsys.readouterr().out
    assert cli.main(["features", "--json"]) == 0
    features = json.loads(capsys.readouterr().out)["modules"]
    enterprise = [m for m in features if m["name"] == "enterprise"]
    assert [(m["key"], m["title"]) for m in enterprise] == [("enterprise", "Enterprise")]
