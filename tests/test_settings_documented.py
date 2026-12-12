# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches
"""Every environment variable the server reads is documented where users look.

The example configuration file these tests replaced described settings that
no code read any more, while several variables the code does read were
documented nowhere. The tests tie the documentation to the source.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "alphafold_sovereign"
_READERS = {"os.environ.get", "os.getenv"}


def _variables_read() -> set[str]:
    """Names passed as literals to ``os.environ.get``, ``os.getenv`` or ``os.environ[...]``."""
    names: set[str] = set()
    for path in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in _READERS:
                key = node.args[0] if node.args else None
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
                key = node.slice
            else:
                continue
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                names.add(key.value)
    return names


def _settings_table() -> set[str]:
    text = (ROOT / "docs" / "installation.md").read_text(encoding="utf-8")
    section = text.split("\n## Settings\n", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `([A-Z0-9_]+)` \|", section, re.MULTILINE))


def _smithery_variables() -> set[str]:
    text = (ROOT / "smithery.yaml").read_text(encoding="utf-8")
    block = text.split("\nenv:\n", 1)[1]
    return set(re.findall(r"^  ([A-Z0-9_]+):$", block.split("\n\n", 1)[0], re.MULTILINE))


def test_the_scan_sees_the_variables_it_should() -> None:
    assert {"ALPHAFOLD_OFFLINE", "ALPHAFOLD_RATE_LIMIT", "NCBI_API_KEY"} <= _variables_read()


def test_the_settings_table_lists_exactly_the_variables_read() -> None:
    assert _settings_table() == _variables_read()


def test_the_install_guide_and_smithery_name_every_variable_read() -> None:
    guide = (ROOT / "llms-install.md").read_text(encoding="utf-8")
    missing = sorted(name for name in _variables_read() if f"`{name}`" not in guide)
    assert not missing, f"llms-install.md does not name {missing}"
    assert _smithery_variables() == _variables_read()


def test_no_configuration_file_is_offered() -> None:
    """Nothing reads one, so an example of one only misleads."""
    assert not (ROOT / "config.example.json").exists()
    source = "\n".join(p.read_text(encoding="utf-8") for p in SOURCE.rglob("*.py"))
    assert "config.json" not in source
