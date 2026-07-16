import json
import pathlib

DEFAULT_PATH = pathlib.Path(__file__).parents[2] / "openapi.json"


def write_schema(path: pathlib.Path) -> None:
    from api.main import app

    schema = app.openapi()
    path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")


def main() -> None:
    write_schema(DEFAULT_PATH)
