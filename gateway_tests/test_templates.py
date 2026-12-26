"""Every template Brightbean ships, as the panel gets it. A red test here after an update names the new texts."""

import json
from typing import Any

import pytest
from apps.flows.portability import library

from gateway import templates
from gateway.templates_de import NAMES, TEXTS, WORDS

DOCUMENTS = {path.stem: library.read_template(path)[0] for path in library.template_paths()}


def _strings(value: Any, key: str = "") -> list[tuple[str, str]]:
    if isinstance(value, dict):
        return [found for k, v in value.items() for found in _strings(v, k)]
    if isinstance(value, list):
        return [found for item in value for found in _strings(item, "text" if key == "texts" else key)]
    return [(key, value)] if isinstance(value, str) else []


@pytest.mark.parametrize("slug", DOCUMENTS)
def test_everything_is_german_and_fits(slug: str) -> None:
    german = {*TEXTS.values(), *NAMES.values(), *WORDS.values()}
    document = templates.rework(DOCUMENTS[slug])
    left = []
    for key, text in _strings({"flows": document["flows"]}):
        if key in templates.READ | {"name", "tag", "field", "include_keywords"}:
            left += [part for part in text.split("\n\n") if part not in german]
        if key == "label":
            assert len(text) <= 20, text
        if key == "include_keywords":
            assert text == text.strip()
    assert left == []
    assert "first_name}}" not in json.dumps(document)


def test_the_logic_stays_as_it_was() -> None:
    def shape(value: Any) -> Any:
        if isinstance(value, dict):
            kept = {k: v for k, v in value.items() if k not in templates.READ | templates.NAMED | {"texts"}}
            return {k: shape(v) for k, v in kept.items() if k not in templates.TYPED}
        return [shape(item) for item in value] if isinstance(value, list) else value

    for document in DOCUMENTS.values():
        assert shape(templates.rework(document)) == shape(document)


def test_a_field_is_named_the_same_everywhere() -> None:
    document = json.dumps(templates.rework(DOCUMENTS["sms-appointment-reminder"]))
    assert "{{Wunschtermin}}" in document
    booking = templates.rework(DOCUMENTS["telegram-booking-enquiry"])
    fields = booking["requirements"]["custom_field"]
    assert {"key": "wunschtermin", "name": "Wunschtermin"}.items() <= next(
        f for f in fields if f["key"][0] == "w"
    ).items()
