"""Tests of myjson.py"""

import json

import demjson3
import pytest

from myjson import fix_json, parse_json


@pytest.mark.parametrize(
    "text, data",
    [
        (r'{"a": "one"}', {"a": "one"}),
        (r'{"a": "say \"hi\""}', {"a": 'say "hi"'}),
        (r'{"a": "one \" quote"}', {"a": 'one " quote'}),
        # Strings ending with a backslash.
        (r'{"a": "..\\"}', {"a": "..\\"}),
        (r'{"a": "..\\", "b": "\\\""}', {"a": "..\\", "b": '\\"'}),
        # Newlines inside strings, and between them.
        ('{"a": "one\ntwo"}', {"a": "one\ntwo"}),
        ('{"a": "one\n\\"two\\"\nthree"}', {"a": 'one\n"two"\nthree'}),
        ('{"a": "..\\\\",\n"b": "one\ntwo"}', {"a": "..\\", "b": "one\ntwo"}),
    ],
)
def test_fix_json(text: str, data: dict[str, str]) -> None:
    assert json.loads(fix_json(text)) == data


@pytest.mark.parametrize(
    "extra",
    ["", ";", "}", ',\n{"b": "two"}', '\n{"b": "two"}', "\n</body>"],
)
@pytest.mark.parametrize("data", [{"a": "one"}, [{"a": "one"}]])
def test_parse_json_ignores_text_after_first_value(
    data: dict | list, extra: str
) -> None:
    assert parse_json(json.dumps(data) + extra) == data


@pytest.mark.parametrize(
    "text",
    [
        '"a": "one"}',
        '{"a": "one" "b": "two"}',
        '{"a": "one"',
        "",
    ],
)
def test_parse_json_broken(text: str) -> None:
    with pytest.raises(demjson3.JSONDecodeError):
        parse_json(text)
