"""X0053: a CSV row with a blank density takes the material's usual density, not PLA's 1.24 for every material."""
import pytest

from spoolwarden.csv_io import _spool_row_to_item

ROW = {"vendor": "Acme", "name": "Black", "net": "1000"}  # the smallest row the import accepts, without material


@pytest.mark.parametrize("material, want", [("ABS", 1.04), ("PETG", 1.27), ("tpu 95A", 1.21), ("PLA", 1.24),
                                            ("Mystery", 1.24)])
def test_a_blank_density_follows_the_material(material, want):
    item, problems = _spool_row_to_item({**ROW, "material": material, "density": ""})
    assert not problems
    assert item["density"] == want


def test_a_density_given_in_the_file_wins():
    item, _ = _spool_row_to_item({**ROW, "material": "ABS", "density": "1.10"})
    assert item["density"] == 1.10
