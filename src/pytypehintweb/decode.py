from collections.abc import Callable
from typing import Any

from pytypehint import Field, FileHint, List, Shape, Signature, Str, Struct, Tuple

# Reserved keys of the discriminated transport, mirrored from the core. A field
# can never carry them: field names must be identifiers, and neither is.
_TYPE = "$type"
_VALUE = "$value"

_Resolver = Callable[[str], str]
_Check = Callable[[str, FileHint], None]
_Visit = Callable[[str, FileHint], str]


def decode(schema: Signature | Struct, data: Any, *,
           file_resolver: _Resolver | None = None,
           file_check: _Check | None = None) -> Any:
    # Prepare a JSON-parsed transport object for schema.build().
    #
    # The answer is a dict for the transport this is written for, but the return
    # type says Any because it is not one for every input: decode prepares and
    # does not validate, so a `data` that is not a dict is handed back as it
    # came, for build() to report. Promising dict[str, Any] would be a promise
    # the function does not keep, and a caller would be typed into trusting it.
    #
    # The portable representation belongs to the core, and schema.decode() is
    # where it lives: it restores the float a JSON writer flattened to an int,
    # the date and time the wire carried as text and the enum member it carried
    # as a name, and it consumes the discriminated wrapper wherever the exact
    # value is enough on its own. pytypehintweb does not repeat any of that —
    # one reading of the transport is what keeps the browser and the core
    # agreeing on what a value means.
    #
    # What the core deliberately does not own is storage. file_resolver, when
    # given, is called with the reference at every file node of the decoded
    # tree and its return value continues down the pipeline, so a host can map
    # a reference to a path or an object-store key without decode knowing what
    # storage means. An exception it raises propagates unchanged.
    #
    # file_check, when given, is called first, with the reference and the
    # FileHint of its node: the size bounds are declared in the schema, but only
    # the host has the file to weigh. It refuses by raising.
    fields = _fields_of(schema)
    decoded = schema.decode(data)

    if file_resolver is None and file_check is None:
        return decoded

    def visit(reference: str, hint: FileHint) -> str:
        if file_check is not None:
            file_check(reference, hint)

        return reference if file_resolver is None else file_resolver(reference)

    return _resolve_fields(fields, decoded, visit)


def _fields_of(schema: Any) -> tuple[Field, ...]:
    if type(schema) is Struct:
        return schema.fields

    if type(schema) is Signature:
        return schema.params

    raise TypeError(
        f"decode expects a compiled Signature or Struct, got "
        f"{type(schema).__name__}")


def _resolve_fields(fields: tuple[Field, ...], data: Any,
                    visit: _Visit) -> Any:
    if type(data) is not dict:
        # Not the shape the walk descends; build() reports the mismatch.
        return data

    known = {field.name: field for field in fields}
    result = {}

    for key, value in data.items():
        # An unknown key travels intact, and only a string can name a field.
        field = known.get(key) if type(key) is str else None
        result[key] = (value if field is None
                       else _resolve(field.shape, value, visit))

    return result


def _resolve(shapes: tuple[Shape, ...], value: Any,
             visit: _Visit) -> Any:
    # A None is a value, not a path to descend, so nothing below it — the file
    # resolver included — ever sees it. A field the transport omits entirely is
    # never reached at all: it takes its default.
    if type(value) is str:
        # The resolver only fires on an unambiguous file reading: a lone Str
        # carrying FileHint. The core admits at most one Str per option group —
        # two would share the option id "str" — so the count is a guard for
        # shapes assembled by hand rather than a case the compiler can produce.
        strings = [s for s in shapes if type(s) is Str]

        if len(strings) == 1 and strings[0].file_hint is not None:
            return visit(value, strings[0].file_hint)

        return value

    if type(value) is list:
        lists = [s for s in shapes if type(s) is List]

        # A bare list only reaches here with a single List branch; a union of
        # lists shares one Python type, so the core keeps its wrapper and the
        # branch below names which List this is.
        if len(lists) == 1:
            return [_resolve(lists[0].item, item, visit) for item in value]

        return value

    if type(value) is tuple:
        tuples = [s for s in shapes if type(s) is Tuple]

        # The core restores an array to a tuple only where the slot is one
        # unambiguous Tuple; a union of tuples keeps its wrapper and reaches
        # here through its $value with the branch already named. A tuple goes
        # back out a tuple, so build() still gets the exact type.
        if len(tuples) == 1:
            return tuple(
                _resolve(_tuple_slot(tuples[0], index), item, visit)
                for index, item in enumerate(value))

        return value

    if type(value) is dict:
        return _resolve_dict(shapes, value, visit)

    return value


def _tuple_slot(shape: Tuple, index: int) -> tuple[Shape, ...]:
    # The options of one position: the repeated slot of a variadic tuple, the
    # position's own otherwise. A position past a fixed size has none, so
    # nothing in it is walked and build() reports the length.
    if shape.variadic:
        return shape.items[0]

    if index < len(shape.items):
        return shape.items[index]

    return ()


def _transport_type(shape: Shape) -> type:
    # The runtime type a value arrives as — a dataclass as a dict, anything else
    # as its pytype. This is the grouping the core keeps a wrapper for.
    return dict if type(shape) is Struct else shape.pytype


def _kept_branch(shapes: tuple[Shape, ...], discriminator: Any) -> Shape | None:
    # The core leaves a wrapper standing only where several options share one
    # runtime type, because there the discriminator is still what tells them
    # apart. Dataclasses are left out: they share the dict and name themselves
    # inline instead. Anywhere else a wrapper is malformed transport the core
    # declined to consume, and descending into one would hand the host a
    # reference from a path that never carried a wrapped value.
    groups: dict[type, list[Shape]] = {}

    for shape in shapes:
        groups.setdefault(_transport_type(shape), []).append(shape)

    for transport, group in groups.items():
        if len(group) == 1 or transport is dict:
            continue

        for shape in group:
            if shape.option_id() == discriminator:
                return shape

    return None


def _resolve_dict(shapes: tuple[Shape, ...], value: dict[str, Any],
                  visit: _Visit) -> Any:
    # decode() has already run, so a wrapper still standing is one the core
    # kept, and its payload is data like any other. A dict that merely resembles
    # a wrapper — on a path that never travels wrapped, or naming a branch that
    # does not — is malformed transport, and it travels intact for build() to
    # report. Nothing below it is walked and the resolver never sees it.
    if set(value) == {_TYPE, _VALUE}:
        branch = _kept_branch(shapes, value[_TYPE])

        if branch is None:
            return value

        return {_TYPE: value[_TYPE],
                _VALUE: _resolve((branch,), value[_VALUE], visit)}

    structs = [s for s in shapes if type(s) is Struct]

    # Several dataclasses are told apart by an inline "$type", by the same
    # class name the core matches. The key itself is not a field: _resolve_fields
    # finds no field named "$type" and passes it through.
    if len(structs) > 1:
        structs = [s for s in structs if s.cls.__name__ == value.get(_TYPE)]

    if len(structs) == 1:
        return _resolve_fields(structs[0].fields, value, visit)

    return value
