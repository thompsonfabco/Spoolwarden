"""The Add form and CSV import agree on unopened spools and optional prices."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden.csv_io import _spool_row_to_item
from spoolwarden.web.intake.upload import _parse_add_items


def test_manual_and_csv_price_defaults(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise Add form validation")
    static = Path(__file__).parents[1] / "spoolwarden" / "web" / "static"
    shutil.copyfile(static / "app-add-helpers.js", tmp_path / "helpers.js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    (tmp_path / "app-core.js").write_text(
        "export const SW={t:k=>k}, MAX_EDGE=0, QUALITY=0, h=null, openHere=null, tt=null;", encoding="utf-8")
    (tmp_path / "app-recent-helpers.js").write_text("export const sharing=null;", encoding="utf-8")
    code = """
    import {newIntakeItem, addParse, invalid, wire} from "./helpers.js";
    const cases = ["0", "0.00", null, "", "-2", "21.50", "bad", "0x0", "0b0", "0o0", "0x10", "0,00", "21,50", "+.75", "2e1", "1.2e-1"];
    console.log(JSON.stringify(cases.map(raw => {
      const item = newIntakeItem({}, {vendor:"Acme", name:"Grey", material:"PLA"});
      item._text = {};
      if (raw !== null) {
        item._text.price_per_kg = raw;
        item.price_per_kg = raw === "" ? null : addParse(raw, "price_per_kg");
      }
      return [raw, invalid(item), wire(item)];
    })));
    """
    output = subprocess.check_output([node, "--input-type=module", "-e", code], cwd=tmp_path, timeout=15)
    for raw, invalid, item in json.loads(output):
        row = {"vendor": "Acme", "name": "Grey", "material": "PLA", "net": "1000"}
        if raw is not None:
            row["price_per_kg"] = raw.replace(",", ".")  # the form also accepts a decimal comma
        imported, problems = _spool_row_to_item(row)
        assert invalid == [p["column"] for p in problems], raw
        if raw in ("-2", "bad", "0x0", "0b0", "0o0", "0x10"):
            assert invalid == ["price_per_kg"]
            continue
        assert not invalid
        parsed, errors = _parse_add_items([item])
        assert not errors
        assert parsed[0].get("price_per_kg") == imported.get("price_per_kg")
        if raw in ("0", "0.00", "0,00"):
            assert "price_per_kg" not in item
        assert item["sealed"] is imported["sealed"] is True
