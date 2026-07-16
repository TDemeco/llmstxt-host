import json
import os
import pathlib
import subprocess
import sys

from api.export_openapi import write_schema


def test_app_imports_with_empty_environment():
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DATABASE", "LLM", "API_"))
    }
    result = subprocess.run(
        [sys.executable, "-c", "import api.main, api.export_openapi, api.tasks, api.migrate"],
        env=env,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr.decode()


def test_export_is_deterministic(tmp_path: pathlib.Path):
    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    write_schema(first)
    write_schema(second)
    assert first.read_bytes() == second.read_bytes()
    text = first.read_text()
    assert text.endswith("\n")
    assert "/api/health" in json.loads(text)["paths"]
    # Two same-process runs are byte-identical even without sorted keys,
    # so pin the sorting itself or the cross-run drift check can flap.
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
