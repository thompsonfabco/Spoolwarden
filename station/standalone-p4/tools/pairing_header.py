"""Generate the two wire format strings from the Hub without importing it."""
import ast
import json
from pathlib import Path
import sys

SOURCE = Path(__file__).resolve().parents[3] / "server/spoolwarden/station_requests.py"


def wire_format(module, name, arguments):
    function, = (node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == name)
    digest, = (node for node in ast.walk(function)
               if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "sha256")
    encoded, = digest.args
    if not (isinstance(encoded, ast.Call) and isinstance(encoded.func, ast.Attribute)
            and encoded.func.attr == "encode" and isinstance(encoded.func.value, ast.JoinedStr)):
        raise ValueError(f"Review the Hub {name} digest input")
    template = encoded.func.value
    names = []
    parts = []
    for part in template.values:
        if isinstance(part, ast.Constant) and part.value.isascii() and "%" not in part.value and "\0" not in part.value:
            parts.append(part.value)
        elif (isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name)
              and not part.format_spec and part.conversion == -1):
            names.append(part.value.id)
            parts.append("%s")
        else:
            raise ValueError(f"Review the Hub {name} wire format")
    if names != arguments:
        raise ValueError(f"Review the Hub {name} argument order")
    return json.dumps("".join(parts))


def generate(target):
    module = ast.parse(SOURCE.read_text(encoding="utf-8"))
    commitment = wire_format(module, "commitment", ["secret"])
    code = wire_format(module, "comparison_code", ["fp", "secret", "nonce"])
    data = (f"#pragma once\n#define WS_COMMIT_FORMAT {commitment}\n"
            f"#define WS_CODE_FORMAT {code}\n")
    if not target.exists() or target.read_text(encoding="ascii") != data:
        target.write_text(data, encoding="ascii")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
