"""Schema 是字段与多选枚举的唯一来源。"""
import json

from jsonschema import Draft202012Validator

from ..resources import ROOT

SCHEMA = json.loads((ROOT / "schemas/understanding_v1.json").read_text(encoding="utf-8"))
Draft202012Validator.check_schema(SCHEMA)
_VALIDATOR = Draft202012Validator(SCHEMA)


def validate(data):
    if not _VALIDATOR.is_valid(data):
        raise ValueError("invalid_understanding")
    if not any(v for group in data.values() for v in group.values()):
        raise ValueError("no_facts")
    return data


def prompt():
    enums = []
    for group, section in SCHEMA["properties"].items():
        for name, prop in section["properties"].items():
            choices = prop.get("items", {}).get("enum")
            if choices:
                enums.append(f"{group}.{name} 可选 " + "、".join(choices))
    template = (ROOT / "prompts/understanding_v1.txt").read_text(encoding="utf-8")
    return template.replace("{{ENUMS}}", "\n".join(enums))
