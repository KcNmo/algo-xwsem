"""Schema 是字段与多选枚举的唯一来源。"""
import json

from jsonschema import Draft202012Validator

from ..resources import ROOT

VERSION = 2
SCHEMAS = {v: json.loads((ROOT / f"schemas/understanding_v{v}.json").read_text(encoding="utf-8"))
           for v in (1, VERSION)}
SCHEMA = SCHEMAS[VERSION]
for schema in SCHEMAS.values():
    Draft202012Validator.check_schema(schema)
_VALIDATORS = {v: Draft202012Validator(schema) for v, schema in SCHEMAS.items()}
RETRY_PROMPT = (ROOT / "prompts/retry_v2.txt").read_text(encoding="utf-8").strip()


def validate(data, version=VERSION):
    if version not in _VALIDATORS or not _VALIDATORS[version].is_valid(data):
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
                enums.append(f"{group}.{name} 最多 {prop['maxItems']} 项，可选 " + "、".join(choices))
    template = (ROOT / "prompts/understanding_v2.txt").read_text(encoding="utf-8")
    education = (ROOT / "prompts/education_v1.txt").read_text(encoding="utf-8").strip()
    return template.replace("{{EDUCATION}}", education).replace("{{ENUMS}}", "\n".join(enums))
