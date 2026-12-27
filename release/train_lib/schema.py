"""A small validator for the two contracts' schemas: the hook's (hook_schema.json) and the release command's
(release_schema.json). Stdlib only.

It reads the subset of JSON Schema they use, so a project can check its replies with any standard
validator too:

  type (one name or a list), properties, required, additionalProperties (false or a schema),
  propertyNames, items, enum, const, minItems, maxItems, minLength, maxLength, minimum,
  maximum, exclusiveMinimum, pattern, oneOf, $ref (local, "#/$defs/NAME").

A oneOf whose branches each fix the same one of TAGS ("kind", "state", "accepted") with a const is read as a
tagged union: the branch is the one for the value's tag, so a bad verdict says what's wrong with it, not that it
matches none of nine shapes. A null branch beside them stands apart: it only ever matches null. validate returns
the first problem as one line, or None.
"""

import re

TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
}


class SchemaError(Exception):
    """The schema itself is broken: a bug in the contract, not in a reply."""


def resolve(schema, root):
    while isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise SchemaError(f"unsupported $ref {ref!r}")
        try:
            schema = root["$defs"][ref[len("#/$defs/"):]]
        except KeyError:
            raise SchemaError(f"no definition for {ref!r}")
    return schema


def same_value(value, fixed):
    """Whether they're equal as JSON: Python says True == 1, JSON doesn't."""
    return isinstance(value, bool) is isinstance(fixed, bool) and value == fixed


TAGS = ("kind", "state", "accepted")


def tag_of(branch, root, tag):
    """The const branch fixes tag with, or None."""
    return ((resolve(branch, root).get("properties") or {}).get(tag) or {}).get("const")


def validate(value, schema, root=None, path="reply"):
    """The first way value breaks schema, as one line naming where, or None."""
    root = schema if root is None else root
    schema = resolve(schema, root)
    if schema is True or schema == {}:
        return None
    if schema is False:
        return f"{path} is not allowed"
    expected = schema.get("type")
    if expected is not None:
        names = expected if isinstance(expected, list) else [expected]
        if not any(TYPES[name](value) for name in names):
            return f"{path} must be {' or '.join(names)}, not {type_name(value)}"
    if "const" in schema and not same_value(value, schema["const"]):
        return f"{path} must be {schema['const']!r}"
    if "enum" in schema and not any(same_value(value, option) for option in schema["enum"]):
        return f"{path} must be one of {', '.join(repr(option) for option in schema['enum'])}"
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            return f"{path} must not be empty" if schema.get("minLength") == 1 else f"{path} is too short"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"{path} is longer than {schema['maxLength']} characters"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"{path} doesn't match {schema['pattern']}"
    if TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path} must be at least {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path} must be at most {schema['maximum']}"
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return f"{path} must be more than {schema['exclusiveMinimum']}"
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            return f"{path} needs at least {schema['minItems']} item(s)"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"{path} has more than {schema['maxItems']} items"
        if "items" in schema:
            for index, item in enumerate(value):
                problem = validate(item, schema["items"], root, f"{path}[{index}]")
                if problem:
                    return problem
    if isinstance(value, dict):
        for name in schema.get("required") or ():
            if name not in value:
                return f"{path} lacks {name!r}"
        properties = schema.get("properties") or {}
        extra = schema.get("additionalProperties", True)
        names = schema.get("propertyNames")
        for name, item in value.items():
            if names is not None:
                problem = validate(name, names, root, f"{path} key {name!r}")
                if problem:
                    return problem
            if name in properties:
                problem = validate(item, properties[name], root, f"{path}.{name}")
            elif extra is False:
                problem = f"{path} has {name!r}, which the contract doesn't define"
            else:
                problem = validate(item, extra, root, f"{path}.{name}")
            if problem:
                return problem
    if "oneOf" in schema:
        return one_of(value, schema["oneOf"], root, path)
    return None


def one_of(value, branches, root, path):
    if value is not None:
        branches = [branch for branch in branches if resolve(branch, root).get("type") != "null"] or branches
    for tag in TAGS:
        kinds = [tag_of(branch, root, tag) for branch in branches]
        if any(kind is None for kind in kinds):
            continue
        picked = [branch for branch, kind in zip(branches, kinds)
                  if isinstance(value, dict) and same_value(value.get(tag), kind)]
        if not picked:
            return f"{path}.{tag} must be one of {', '.join(repr(kind) for kind in kinds)}"
        # A state's own rules name it: "reply.deploy (failed) lacks 'reason'".
        named = f"{path} ({value[tag]})" if tag == "state" else path
        return validate(value, picked[0], root, named)
    matches = [branch for branch in branches if validate(value, branch, root, path) is None]
    if len(matches) == 1:
        return None
    if not matches:
        return validate(value, branches[0], root, path) or f"{path} matches none of its shapes"
    return f"{path} matches more than one of its shapes"


def type_name(value):
    for name in ("null", "boolean", "integer", "number", "string", "array", "object"):
        if TYPES[name](value):
            return name
    return type(value).__name__
