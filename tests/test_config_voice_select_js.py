"""Regression test for issue #28: configured non-curated Piper voice must survive page load."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = (
    Path(__file__).resolve().parents[1] / "src/skywarnplus_ng/web/templates/configuration.html"
)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

_HARNESS = r"""
const catalog = %(catalog)s;
const els = {};
function makeSelect(value) {
  const sel = {
    tagName: 'SELECT', options: [], firstChild: null, _value: value || '',
    get value() { return this._value; },
    set value(v) {
      // Like a real <select>: only an existing option can be selected.
      this._value = this.options.some((o) => o.value === v) ? v : '';
    },
    set selectedIndex(i) { this._value = this.options[i] ? this.options[i].value : ''; },
    appendChild(o) { this.options.push(o); this.firstChild = this.options[0]; },
    removeChild() { this.options.shift(); this.firstChild = this.options[0] || null; },
    insertBefore(o) { this.options.unshift(o); this.firstChild = this.options[0]; },
  };
  return sel;
}
els.tts_voice = makeSelect('');
els.tts_voice_region = { value: 'Americas' };
els.tts_show_all_voices = { checked: false };
els.tts_voice_count_hint = { textContent: '' };
global.document = {
  getElementById: (id) => els[id] || null,
  createElement: () => ({ value: '', textContent: '', title: '' }),
};
global.ttsVoicesCatalog = catalog;
global.ttsVoiceDefault = 'en_US-kristin-medium.onnx';
global.updateTtsVoiceHint = function () {};
%(functions)s
renderTtsVoiceSelect(%(want)s);
console.log(JSON.stringify({
  value: els.tts_voice.value,
  options: els.tts_voice.options.map((o) => o.value),
}));
"""


def _extract(name: str, source: str) -> str:
    match = re.search(rf"    function {name}\(.*?\n    \}}\n", source, re.S)
    assert match, f"{name} not found in configuration.html"
    return match.group(0)


def _run(want: str, catalog: list[dict]) -> str:
    source = TEMPLATE.read_text(encoding="utf-8")
    functions = "\n".join(
        _extract(name, source)
        for name in (
            "filteredTtsVoiceOptions",
            "normalizeTtsVoicePreference",
            "ensureTtsVoiceOption",
            "renderTtsVoiceSelect",
        )
    )
    script = _HARNESS % {
        "catalog": json.dumps(catalog),
        "functions": functions,
        "want": json.dumps(want),
    }
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["value"] in result["options"], "selected voice must exist in options"
    return result["value"]


def _voice(
    file: str, label: str, *, installed: bool, curated: bool, region: str = "Americas"
) -> dict:
    return {
        "id": file.removesuffix(".onnx"),
        "file": file,
        "label": label,
        "installed": installed,
        "catalog": True,
        "region": region,
        "curated": curated,
    }


CATALOG = [
    _voice(
        "es_MX-ald-medium.onnx", "Ald — Spanish (Mexico), medium", installed=False, curated=True
    ),
    _voice(
        "en_US-kristin-medium.onnx",
        "Kristin — English (United States), medium",
        installed=False,
        curated=True,
    ),
    _voice(
        "en_US-amy-medium.onnx",
        "Amy — English (United States), medium",
        installed=True,
        curated=False,
    ),
]


def test_non_curated_configured_voice_is_preserved() -> None:
    assert _run("en_US-amy-medium.onnx", CATALOG) == "en_US-amy-medium.onnx"


def test_voice_missing_from_catalog_is_preserved() -> None:
    assert _run("en_US-custom_thing-medium.onnx", CATALOG) == "en_US-custom_thing-medium.onnx"
