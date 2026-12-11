"""The screen walk: what the viewer mounts for a stored screen, and the PVs it binds.

A port of the runtime's ``expandScreen`` (``canopy-screen-runtime``
``packages/runtime/src/render/collectPVs.ts``), the one executable definition
of the walk. The runtime pins it as test vectors (``expand-vectors.json``, homed
in the sdk as ``packages/screen-ir/test-vectors/expand.json``); canopy's copy is
``tests/canopy_mcp/fixtures/expand-vectors.json`` and every case runs against
this module.

- :func:`expand` lists every node the renderer mounts, per screen instance (the
  top screen, then each embedded screen in document order), with its
  macro-substituted base props. It does not descend into the children of an
  ``embedded-display`` (its embed expands through ``file``, narrowed to one
  group by its ``group``: :func:`select_group`), an ``unknown-widget`` or an
  unmapped type.
- :func:`expanded_pvs` is the runtime collector's PV list, sorted and unique.
- :func:`visits` is the walk itself, raw node beside expanded node, for the
  callers that judge what a node does (the write-binding listing).

**Hidden nodes.** A node whose substituted base props carry a ``visible`` that
hides it (``false``, or a text that reads ``false``, ``no`` or ``0``) is neither
listed nor descended into, and its channels are not collected: the rule the
runtime, the renderer and the vectors share. An embed takes its index from that
walk alone: a hidden embed that names a file keeps the index it would have had
and is not expanded, an embed under a hidden node takes none.
``include_hidden=True`` (the safety listings) also lists the hidden nodes and
what is under them, with ``hidden: true``, and expands their embeds. The indices do not move: a hidden embed's instance uses the index it
reserved (``/0:E1``), an embed under a hidden node has none and is keyed
``<parent>/h:<node id>``.

**Loading embeds.** Refs fold through the chain of embedding documents with
``check.refs``'s ``fold_ref``, and an embed is loaded by file path under
``screens/`` (never through the draft-id rule, so a dotted or spaced name loads
as the viewer loads it). The files come from a tree (``check.refs.Tree``); a
``DraftStore`` is read through its ``StoreTree``. With a ``listing``, an embed
loads only when its path is in the listing as that exact string, and is read by
that string: the answer is the same on a case-insensitive host. An embed that
names no file, climbs above the root, leaves ``screens/``, holds text that is
not a JSON document or declares an unsupported ``schemaVersion`` is skipped and
keeps its index, as the renderer shows an error box there.

**Macros** follow the runtime's ``macros.ts``. A reference is ``${NAME}`` or
``$(NAME)``, with an optional default (``${NAME=text}``) that applies when the
name has no value. Text is scanned again from the start after each replacement, so a
value may name another macro and a name may be built of references (``$(P$(I))``); an
escaped reference (``\\$(NAME)``) stays text. An embed's ``file`` is the exception: it is
expanded in passes of one replacement each, with no escapes. The macro list of an embedded display (``props.macros``) and
of an ``open_display`` action (``actions[*].macros``) is left as written by
prop substitution; :func:`child_macros` resolves it when the list is applied: a
value reads another name of the same list first, then the parent, and a
reference to the name being defined reads the parent. An embed's ``file`` is
substituted with the macros the node hands on, and a file written with a macro
is followed only when the result is a plain path (:func:`is_plain_screen_path`) and
no macro value in it makes a dot segment or holds a separator or control character.
The built-in macros ``DID`` and ``DNAME`` are given to every top screen
(:func:`top_screen_macros`); the walk has no open screen, so ``DID`` is the
fixed :data:`STATIC_DISPLAY_ID`.

Stdlib only, besides ``canopy_mcp.store``, ``canopy_mcp.check`` and
``canopy_mcp.channels`` (the node set and the channel-key rule).
"""

from __future__ import annotations

import re
import json
import unicodedata
from typing import Any, TypedDict
from dataclasses import dataclass
from urllib.parse import unquote
from collections.abc import Callable, Iterator, Collection

from canopy_mcp.store import DraftStore
from canopy_mcp.channels import (
    EMBED_TYPE,
    LOC_PREFIX,
    FORMULA_PREFIX,
    iter_channels,
    mounts_children,
)
from canopy_mcp.check.refs import (
    Tree,
    StoreTree,
    exists,
    fold_ref,
    join_ref,
    screen_key,
    screen_path,
    normalize_path,
)
from canopy_mcp.check.schema import SUPPORTED_VERSIONS

__all__ = [
    "BUILT_IN_MACROS",
    "STATIC_DISPLAY_ID",
    "ExpandedNode",
    "Visit",
    "child_macros",
    "expand",
    "expanded_pvs",
    "has_macro",
    "is_plain_screen_path",
    "is_unresolved",
    "macro_names",
    "open_display_target",
    "props_of",
    "raw_channels",
    "substitute",
    "substitute_once",
    "top_screen_macros",
    "visits",
]

MAX_DEPTH = 8

# The characters of a reference name: ASCII word characters, as JavaScript's `\w`.
_NAME_RUN = re.compile(r"[A-Za-z0-9_]*")
_CLOSER = {"(": ")", "{": "}"}
# Upper bound on default-substitution passes, as the runtime's resolveScreenMacros.
_MAX_DEFAULT_PASSES = 5
# Phoebus `MacroHandler.MAX_RECURSION`: replacements before a text counts as never resolving.
_MAX_REPLACEMENTS = 100
# How many characters longer than its template one expansion may make a text, as the
# runtime's MAX_EXPANSION_GROWTH. A macro list or declared defaults resolve name by name,
# each value reading the ones before it, so values that each name the previous one twice
# double at every step; past this bound a text counts as never resolving, as a cycle does.
_MAX_EXPANSION_GROWTH = 4096

#: The built-in macros of a top screen (Phoebus ``$(DID)`` and ``$(DNAME)``).
DISPLAY_ID_MACRO = "DID"
DISPLAY_NAME_MACRO = "DNAME"
BUILT_IN_MACROS = frozenset({DISPLAY_ID_MACRO, DISPLAY_NAME_MACRO})
#: The ``DID`` of a walk. The viewer gives each open screen a new id (``WD<hex>``); a walk
#: has no open screen and its results (a channel index, a report) must not change from
#: one run to the next, so every walk gives the id the first open screen would have.
STATIC_DISPLAY_ID = "WD1"

Macros = dict[str, str]


class ExpandedNode(TypedDict):
    """One node the renderer mounts, in one screen instance.

    The vectors' node shape (``screen``, ``instance``, ``nodeId``, ``type``,
    ``props``, ``ruleChannels``, ``machineBound``) plus ``macros`` (the
    instance's effective macros), ``unresolvedMacro`` (a substituted prop string
    still holds ``${`` or ``$(``, or a macro it uses took an empty default) and
    ``hidden`` (the node, an ancestor or an embedding node carries a base
    ``visible`` that hides it; only ``include_hidden=True`` lists such a node, so
    it is ``False`` on every node of the default walk).
    """

    screen: str
    instance: str
    nodeId: str
    type: str
    props: dict[str, Any]
    ruleChannels: list[str]
    machineBound: bool
    macros: Macros
    unresolvedMacro: bool
    hidden: bool


# --- macros ----------------------------------------------------------------------

_Lookup = Callable[[str], "str | None"]


def _brace_finder(text: str) -> Callable[[int], int]:
    """A finder for ``text``: the index of the brace that closes the one opened at ``open_``; -1 when it does not close.

    The runtime's ``braceFinder``. Nested braces of either kind are skipped and a backslash
    skips the character after it, as Phoebus' ``findClosingBrace`` does. Each opener's answer
    is kept and a nested opener is entered once, on an explicit stack, so the finder reads
    ``text`` a bounded number of times however many openers it is asked about, and no
    nesting depth exhausts the interpreter's.
    """
    known: dict[int, int] = {}
    size = len(text)

    def find(open_: int) -> int:
        answer = known.get(open_)
        if answer is not None:
            return answer
        if not 0 <= open_ < size or text[open_] not in _CLOSER:
            return -1
        # The openers being read, innermost last, and where the innermost reads on.
        frames = [open_]
        i = open_ + 1
        while True:
            frame = frames[-1]
            closer = _CLOSER[text[frame]]
            found = -1
            entered = False
            while i < size:
                c = text[i]
                if c == "\\":
                    i += 1
                elif c == closer:
                    found = i
                    break
                elif c == "(" or c == "{":
                    inner = known.get(i)
                    if inner is None:
                        frames.append(i)
                        i += 1
                        entered = True
                        break
                    if inner < 0:
                        break
                    i = inner
                i += 1
            if entered:
                continue
            frames.pop()
            known[frame] = found
            if found < 0:
                # An opener that does not close leaves every one around it open too.
                for outer in frames:
                    known[outer] = -1
                return -1
            if not frames:
                return found
            i = found + 1

    return find


def _reference_name(text: str, start: int, end: int, *, marked: bool = False) -> tuple[str, int] | None:
    """The name of the reference whose body is ``text[start:end]``, and the index of its ``=`` (-1 when none).

    ``None`` when the body names nothing: the name is the body up to its first ``=`` past the
    start, else the whole body, and must be ``\\w+``; with ``marked``, the value marks in it are
    removed first. Only the name is read, not the rest of the body, so a pass over nested
    references reads each once.
    """
    run = (_MARKED_NAME_RUN if marked else _NAME_RUN).match(text, start, end)
    stop = run.end() if run else start
    if stop == end:
        written, eq = text[start:end], -1
    elif text[stop] == "=" and stop > start:
        written, eq = text[start:stop], stop
    else:
        # A character that is in no name comes before the `=`, if there is one.
        return None
    name = _VALUE_MARKS.sub("", written) if marked else written
    return (name, eq) if name else None


def _lookup_in(macros: Macros) -> _Lookup:
    def lookup(name: str) -> str | None:
        value = macros.get(name)
        return value if isinstance(value, str) else None

    return lookup


def _scan(
    template: str,
    lookup: _Lookup,
    names: set[str] | None = None,
    *,
    marked_names: bool = False,
) -> str:
    """``template`` with each reference replaced by its value, else by its default (itself scanned), else as written.

    One pass with no escapes: the expansion of an embed's file (:func:`substitute_once`) and
    of the helpers that check it. Values are not scanned again. With ``names``, the name of
    every reference met (a default's included) is added to it. With ``marked_names``, a name
    is read without the value marks in it (:func:`_substitute_marked`), so a name built of a
    value (``$(P$(I))``, second pass) is the one :func:`substitute_once` reads. A default is
    the template's own text and is substituted where it stands, on a stack of the defaults'
    closing braces, so nested defaults take no call stack.
    """
    if "$" not in template:
        return template
    closing_brace = _brace_finder(template)
    out: list[str] = []
    done = 0
    # The closing braces of the defaults being substituted, innermost last; the scan stops
    # at the innermost one's.
    defaults: list[int] = []
    limit = len(template)
    i = template.find("$")
    while True:
        if i < 0 or i + 1 >= limit:
            if not defaults:
                break
            # The default ends: its text so far, then on past its closing brace.
            out.append(template[done:limit])
            done = limit + 1
            i = template.find("$", done)
            defaults.pop()
            limit = defaults[-1] if defaults else len(template)
            continue
        end = closing_brace(i + 1)
        if end < 0:
            i = template.find("$", i + 1)
            continue
        reference = _reference_name(template, i + 2, end, marked=marked_names)
        if reference is None:
            # Not a reference; one may still sit inside it.
            i = template.find("$", i + 2)
            continue
        name, eq = reference
        if names is not None:
            names.add(name)
        value = lookup(name)
        if value is not None:
            out.append(template[done:i])
            out.append(value)
            done = end + 1
        elif eq >= 0:
            # The default is substituted where it stands.
            out.append(template[done:i])
            done = eq + 1
            defaults.append(end)
            limit = end
            i = template.find("$", done)
            continue
        i = template.find("$", end + 1)
    return template if done == 0 else "".join(out) + template[done:]


def _expand(template: str, lookup: _Lookup) -> str:
    """``template`` expanded as Phoebus' ``MacroHandler.replace`` does (the runtime's ``expandWith``).

    Each reference is replaced by its value, else by its default, else left as written, and
    the scan starts again from the beginning after each replacement, so a value that holds a
    reference (``B=$(A)b``) and a name built of references (``$(P$(I))``) resolve too. A
    ``$`` with a backslash right before it starts no reference, and every ``\\$`` becomes
    ``$`` at the end. A text that needs more than ``_MAX_REPLACEMENTS`` replacements (a
    cycle), or a replacement that makes it more than ``_MAX_EXPANSION_GROWTH`` characters
    longer than the template, gives the template back as written, each ``\\$`` made ``$``
    as on any other exit.
    """
    if "$" not in template:
        return template
    text = template
    # The text changes with each replacement; its closers are found anew.
    closing_brace = _brace_finder(text)
    replaced = 0
    i = text.find("$")
    while 0 <= i < len(text) - 1:
        if i > 0 and text[i - 1] == "\\":
            i = text.find("$", i + 1)
            continue
        end = closing_brace(i + 1)
        if end < 0:
            i = text.find("$", i + 1)
            continue
        reference = _reference_name(text, i + 2, end)
        value = lookup(reference[0]) if reference is not None else None
        if reference is None or (value is None and reference[1] < 0):
            # Not a reference, or one with no value: scan on inside it.
            i = text.find("$", i + 2)
            continue
        replaced += 1
        if replaced > _MAX_REPLACEMENTS:
            return template.replace("\\$", "$")
        text = text[:i] + (value if value is not None else text[reference[1] + 1 : end]) + text[end + 1 :]
        if len(text) - len(template) > _MAX_EXPANSION_GROWTH:
            return template.replace("\\$", "$")
        closing_brace = _brace_finder(text)
        i = text.find("$")
    return text.replace("\\$", "$")


def substitute(template: str, macros: Macros) -> str:
    """``template`` with every reference ``macros`` names replaced, else its default, else as written.

    The runtime's ``substituteMacros``. An escaped reference (``\\$(NAME)``) is the text
    ``$(NAME)``. Values are scanned again (``B=$(A)b``) and a name may be built of
    references (``$(P$(I))``), as in Phoebus; a reference that never resolves (a cycle) is
    given back as written. An embed's file is not expanded so: see :func:`substitute_once`.
    """
    return _expand(template, _lookup_in(macros))


def substitute_once(template: str, macros: Macros) -> str:
    """``template`` with each reference replaced in one pass, with no escapes (the runtime's ``substituteOnce``).

    How an embed's file is expanded (:func:`_embed_file`); the helpers that check it follow
    it step for step.
    """
    return _scan(template, _lookup_in(macros))


def has_macro(template: str) -> bool:
    """Whether ``template`` holds a ``${NAME}`` or ``$(NAME)`` reference (one with a default too)."""
    return _scan(template, lambda _name: "") != template


def macro_names(template: str) -> set[str]:
    """The names of every reference in ``template``, those inside a default included."""
    names: set[str] = set()
    _scan(template, lambda _name: None, names)
    return names


def _substitute_deep(value: Any, macros: Macros) -> Any:
    if isinstance(value, str):
        return substitute(value, macros)
    if isinstance(value, list):
        return [_substitute_deep(item, macros) for item in value]
    if isinstance(value, dict):
        return {key: _substitute_deep(item, macros) for key, item in value.items()}
    return value


def _substitute_action(action: Any, macros: Macros) -> Any:
    """One ``actions`` entry substituted, the values of its macro list left as written."""
    if not isinstance(action, dict) or not isinstance(action.get("macros"), dict):
        return _substitute_deep(action, macros)
    return {key: item if key == "macros" else _substitute_deep(item, macros) for key, item in action.items()}


def _substitute_props(props: dict[str, Any], macros: Macros) -> dict[str, Any]:
    """Every string prop substituted except the values of a macro list.

    The lists are the node's ``macros`` (an embedded screen's) and the ``macros`` of each of
    its ``actions`` (an opened screen's); :func:`child_macros` resolves them when applied.
    """
    out: dict[str, Any] = {}
    for key, value in props.items():
        if key == "macros" and isinstance(value, dict):
            out[key] = value
        elif key == "actions" and isinstance(value, list):
            out[key] = [_substitute_action(action, macros) for action in value]
        else:
            out[key] = _substitute_deep(value, macros)
    return out


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    return []


def _resolve_screen_macros(doc: dict[str, Any], provided: Macros) -> tuple[Macros, set[str]]:
    """The screen's effective macros, and the defaulted names that came out empty."""
    merged: Macros = {}
    defaulted: list[str] = []
    declared = doc.get("macros")
    for decl in declared if isinstance(declared, list) else []:
        if not isinstance(decl, dict) or not isinstance(decl.get("default"), str):
            continue
        name = decl.get("name")
        if not isinstance(name, str):
            continue
        merged[name] = decl["default"]
        if name not in provided:
            defaulted.append(name)
    merged.update(provided)
    for _ in range(_MAX_DEFAULT_PASSES):
        changed = False
        for name in defaulted:
            current = merged.get(name, "")
            nxt = substitute(current, merged)
            if nxt != current:
                merged[name] = nxt
                changed = True
        if not changed:
            break
    return merged, {name for name in defaulted if merged.get(name) == ""}


def top_screen_macros(
    doc: dict[str, Any], provided: Macros, display_id: str = STATIC_DISPLAY_ID
) -> tuple[Macros, set[str]]:
    """The effective macros of a top screen, and its empty-defaulted names: the screen's own plus ``DID`` and ``DNAME``.

    ``DID`` (``display_id``) and ``DNAME`` (the screen's ``metadata.title``) replace any macro
    of the same name that the screen declares or the caller gives, as the runtime's
    ``topScreenMacros`` does; an embedded screen inherits both.
    """
    merged, empty = _resolve_screen_macros(doc, provided)
    metadata = doc.get("metadata")
    title = metadata.get("title") if isinstance(metadata, dict) else None
    merged[DISPLAY_ID_MACRO] = display_id
    merged[DISPLAY_NAME_MACRO] = title if isinstance(title, str) else ""
    return merged, empty - BUILT_IN_MACROS


def child_macros(parent: Macros, node_macros: dict[str, Any] | None) -> Macros:
    """The macros a node's macro list hands on: the parent's, overridden by the list with its values resolved.

    One resolution for an embedded screen's ``macros`` and an ``open_display`` action's,
    the runtime's ``childMacros``. A value reading another name of the list reads the list
    (``{"A": "${S}:X", "S": "AR01"}`` gives ``AR01:X`` even when the parent has an ``S``), a
    value reading the name being defined reads the parent (``{"P": "${P}:SUB"}``), anything
    else reads the parent; a default applies when neither has a value. The values are
    resolved to a fixpoint, and a cycle ends with its references left as written.
    """
    own = {name: value for name, value in (node_macros or {}).items() if isinstance(value, str)}
    from_parent = _lookup_in(parent)
    for _ in range(len(own) + 1):
        changed = False
        for name in list(own):
            current = own[name]

            def lookup(ref: str, name: str = name) -> str | None:
                return own[ref] if ref != name and ref in own else from_parent(ref)

            nxt = _expand(current, lookup)
            if nxt != current:
                own[name] = nxt
                changed = True
        if not changed:
            break
    return {**parent, **own}


def open_display_target(action: dict[str, Any], macros: Macros) -> tuple[str, Macros]:
    """The file an ``open_display`` action opens under ``macros``, and the macros the opened screen gets.

    The runtime's ``openDisplayTarget``, as Phoebus opens a display: the opened screen gets
    ``macros`` with the action's list resolved by :func:`child_macros` over them, so a macro
    the caller was opened with reaches every screen opened from it. The built-ins ``DID``
    and ``DNAME`` are not handed on (the opened screen has its own); a reference to one in
    the list stays for the opened screen to read. The file is substituted with what is
    handed on, the caller's built-ins included.
    """
    effective = {name: value for name, value in macros.items() if name not in BUILT_IN_MACROS}
    listed = action.get("macros")
    handed = child_macros(effective, listed if isinstance(listed, dict) else None)
    file = action.get("file")
    return substitute(file if isinstance(file, str) else "", {**macros, **handed}), handed


# A control character, space, DEL or backslash: the URL parser drops tabs and newlines and
# reads `\` as `/`, so these can hide a host.
_UNSAFE_PATH_CHAR = re.compile(r"[\x00-\x20\x7f\\]")
# A URL scheme as the WHATWG parser reads one at the start of a ref.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
# The host of the base the runtime resolves a ref against (`https://x.invalid/a/b/`).
_BASE_HOST = "x.invalid"


def _authority_is_base(rest: str) -> bool:
    """Whether the authority at the start of ``rest`` (leading slashes skipped) is the base's origin.

    The WHATWG parser's special-authority rules: userinfo dropped, the default port
    (``443``, or none) kept, the host percent-decoded and lowercased. A host it would refuse
    (empty, a bad port) is not the base's either.
    """
    authority = re.split(r"[/?#]", rest.lstrip("/"), maxsplit=1)[0]
    host = authority.rpartition("@")[2]
    if host.startswith("["):
        return False
    host, colon, port = host.partition(":")
    if colon and port and not (port.isascii() and port.isdigit() and int(port) == 443):
        return False
    host = unicodedata.normalize("NFKC", unquote(host)).lower()
    return host == _BASE_HOST


def _keeps_base_origin(ref: str, *, with_base: bool = True) -> bool:
    """Whether ``new URL(ref, "https://x.invalid/a/b/").origin`` is the base's, as the runtime asks.

    ``with_base=False`` asks it of an absolute URL alone (the path of a ``blob:`` URL).
    """
    match = _SCHEME.match(ref)
    if match is None:
        if not with_base:
            return False
        return not ref.startswith("//") or _authority_is_base(ref)
    scheme = ref[: match.end() - 1].lower()
    rest = ref[match.end() :]
    if scheme == "blob":
        # A blob URL's origin is that of the URL it wraps, when that is http(s).
        return _keeps_base_origin(rest, with_base=False)
    if scheme != "https":
        return False
    if with_base and not rest.startswith("//"):
        # The base's own scheme without a host: a path relative to the base.
        return True
    return _authority_is_base(rest)


def is_plain_screen_path(ref: str) -> bool:
    """Whether ``ref`` is a relative or root-relative path, as the runtime's ``isPlainScreenPath`` says.

    It holds no control character, space, DEL or backslash, and resolving it against a URL
    keeps that URL's origin: no scheme, no host. Dot segments (``%2e`` decoded) fold away
    when the ref is resolved, and a leading ``..`` climbs out of the declaring screen's
    folder, so the first segment that is not ``..`` must not hold a ``:`` either
    (``./https:/x``, ``a/../https:/x``, ``../https:/x``).
    """
    if _UNSAFE_PATH_CHAR.search(ref) or not _keeps_base_origin(ref):
        return False
    folded: list[str] = []
    for segment in re.split(r"[?#]", ref, maxsplit=1)[0].split("/"):
        dot = _dot_segment(segment)
        if segment == "" or dot == ".":
            continue
        if dot == ".." and folded and folded[-1] != "..":
            folded.pop()
        else:
            folded.append(dot or segment)
    return ":" not in next((segment for segment in folded if segment != ".."), "")


def _dot_segments(ref: str) -> list[str]:
    """The ``.`` and ``..`` segments of ``ref``'s path (before ``?``/``#``, ``%2e`` decoded), in order."""
    dots = (_dot_segment(segment) for segment in re.split(r"[?#]", ref, maxsplit=1)[0].split("/"))
    return [dot for dot in dots if dot is not None]


def _dot_segment(segment: str) -> str | None:
    """``.`` or ``..`` when ``segment`` is one, ``%2e`` decoded once in either case."""
    decoded = re.sub("%2e", ".", segment, flags=re.IGNORECASE)
    return decoded if decoded in (".", "..") else None


# Where a macro value starts and ends in `_substitute_marked`'s result (the runtime's
# VALUE_START and VALUE_END).
_VALUE_START = ""
_VALUE_END = ""
_VALUE_MARKS = re.compile(f"[{_VALUE_START}{_VALUE_END}]")
# The characters of a name the marked pass reads: a name's, or a value mark.
_MARKED_NAME_RUN = re.compile(f"[A-Za-z0-9_{_VALUE_START}{_VALUE_END}]*")
_UNSAFE_VALUE = re.compile(r"[\x00-\x20\x7f\\]|%2f|%5c", re.IGNORECASE)


def _substitute_marked(template: str, macros: Macros) -> str:
    """:func:`substitute_once`, each substituted value between ``_VALUE_START`` and ``_VALUE_END``; a default is not marked.

    Run on its own result, it reads a name built of a value as :func:`substitute_once` does
    and marks that name's value too.
    """
    lookup = _lookup_in(macros)

    def marked(name: str) -> str | None:
        value = lookup(name)
        return None if value is None else f"{_VALUE_START}{value}{_VALUE_END}"

    return _scan(template, marked, marked_names=True)


# A whole reference to a name, without a default (the runtime's `withoutReferences`).
_WHOLE_REFERENCE = re.compile(r"\$\{[A-Za-z0-9_]+\}|\$\([A-Za-z0-9_]+\)")
# What may start or close a reference.
_NAMING_CHAR = re.compile(r"[$(){}]")


def _substituted_values(template: str, macros: Macros) -> list[str]:
    """The values :func:`substitute_once` puts into ``template``, in order (the runtime's ``substitutedValues``)."""
    lookup = _lookup_in(macros)
    values: list[str] = []

    def record(name: str) -> str | None:
        value = lookup(name)
        if value is not None:
            values.append(value)
        return value

    _scan(template, record)
    return values


def _plain_macro_values(marked: str) -> bool:
    """Whether the macro values in ``marked`` (a file :func:`_substitute_marked` expanded) are plain.

    No control character, space, DEL, backslash or encoded separator (``%2f``, ``%5c``); no
    ``.`` or ``..`` segment (``%2e`` decoded once) that a value makes or helps make; and no
    empty value right before a ``/``. The template's own dot segments stay allowed.
    """
    depth = 0
    segment = ""
    # Whether a value wrote any part of `segment`.
    from_value = False
    value_start = -1
    for i, c in enumerate(marked):
        if c == _VALUE_START:
            if depth == 0:
                value_start = i
            depth += 1
            from_value = True
        elif c == _VALUE_END:
            depth -= 1
            # A value that supplies a default's `=` splits its marks; refused on purpose, even
            # when the default it opens is harmless.
            if depth < 0:
                return False
            if depth == 0:
                value = _VALUE_MARKS.sub("", marked[value_start + 1 : i])
                if _UNSAFE_VALUE.search(value):
                    return False
                if value == "" and marked[i + 1 : i + 2] == "/":
                    return False
        elif c == "/":
            if from_value and _dot_segment(segment) is not None:
                return False
            segment = ""
            from_value = depth > 0
        else:
            segment += c
            if depth > 0:
                from_value = True
    return depth == 0 and not (from_value and _dot_segment(segment) is not None)


def _embed_file(node: dict[str, Any], props: dict[str, Any], macros: Macros) -> str | None:
    """An embed's file as the renderer resolves it, or ``None`` when it names none or none that may be followed.

    The runtime's ``embedFile``. The node's ``file`` is substituted with the macros the node
    hands its screen (:func:`child_macros` of the declaring instance's macros and the node's
    list), in two passes of :func:`substitute_once` (no re-scan, no escapes), so a macro
    whose value names another resolves too. Every file must come out a plain path
    (:func:`is_plain_screen_path`): no URL, other host or backslash. A file the screen writes
    (the node's ``file``, a ``file`` rule's default or arm value) keeps its own dot segments;
    its macro values must be plain (:func:`_plain_macro_values`), so none climbs out of the
    screens. A value may name other macros only whole, so the second pass never expands a
    reference assembled from pieces, and the expanded file holds exactly the template's own
    dot segments. Any other file a rule gives (a formula's output, from live data) is read as
    such a value: plain, with no dot segment and nothing to expand. No file holds a value
    mark (``_VALUE_START``, ``_VALUE_END``).
    """
    file = props.get("file")
    if not isinstance(file, str):
        return None
    authored = props_of(node).get("file")
    # The base file was substituted with the instance's macros alone; start again from what
    # was written, unless a rule gave another file.
    written = isinstance(authored, str) and substitute(authored, macros) == file
    template = authored if written else file
    # The marks tell values from the template's text below; a file holds none.
    if _VALUE_MARKS.search(template):
        return None
    if not written and not _rule_writes(node, file):
        # Not text the screen writes: data. Nothing expanded, and plain as a value is: no
        # dot segment at all.
        if has_macro(file) or not is_plain_screen_path(file):
            return None
        return None if _UNSAFE_VALUE.search(file) or _dot_segments(file) else file
    node_macros = props.get("macros")
    handed = child_macros(macros, node_macros if isinstance(node_macros, dict) else None)
    once = substitute_once(template, handed)
    ref = substitute_once(once, handed)
    if ref == "" or not is_plain_screen_path(ref):
        return None
    if has_macro(template):
        # A value may name other macros, whole (`${B}`, `$(B)`), and holds no other `$`,
        # bracket or brace; the values those names give hold none at all. So the second
        # pass expands only what a value names, never a reference assembled from pieces
        # or a default inside a value.
        if any(_NAMING_CHAR.search(_WHOLE_REFERENCE.sub("", v)) for v in _substituted_values(template, handed)):
            return None
        if any(_NAMING_CHAR.search(v) for v in _substituted_values(once, handed)):
            return None
        # The file as expanded holds exactly the template's own dot segments: a default
        # the template writes is checked here too.
        if _dot_segments(ref) != _dot_segments(_scan(template, lambda _name: "m")):
            return None
        if any(isinstance(v, str) and (_VALUE_START in v or _VALUE_END in v) for v in handed.values()):
            return None
        # Both passes again with every value marked: they must give the same file (a value
        # that changes how the second pass reads it, by a `$` or a backslash at its edge,
        # does not), and every value in it must be plain, a value read under a name built of
        # another (`$(P$(I))`) included.
        marked = _substitute_marked(_substitute_marked(template, handed), handed)
        if _VALUE_MARKS.sub("", marked) != ref or not _plain_macro_values(marked):
            return None
    return ref


def _js_string(value: Any) -> str:
    """``String(value)`` for a JSON value, as the runtime compares a rule's value with a file."""
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    if isinstance(value, list):
        return ",".join("" if item is None else _js_string(item) for item in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def _rule_writes(node: dict[str, Any], file: str) -> bool:
    """Whether a rule of ``node`` that sets ``file`` writes ``file`` as its default or an arm's value."""
    for rule in _rule_list(node.get("rules")):
        if rule.get("targetProperty") != "file":
            continue
        if "default" in rule and _js_string(rule["default"]) == file:
            return True
        arms = rule.get("conditions")
        if isinstance(arms, list) and any(
            isinstance(arm, dict) and "value" in arm and _js_string(arm["value"]) == file for arm in arms
        ):
            return True
    return False


def _unresolved(raw_props: dict[str, Any], macros: Macros, empty_defaults: set[str]) -> bool:
    """Whether a prop of a node as written still holds a macro once substituted, or used one that took an empty default.

    The values of a macro list are judged as they come out of :func:`child_macros`.
    """
    plain: dict[str, Any] = {}
    lists: list[dict[str, Any]] = []
    for key, value in raw_props.items():
        if key == "macros" and isinstance(value, dict):
            lists.append(value)
        elif key == "actions" and isinstance(value, list):
            rest = []
            for action in value:
                if isinstance(action, dict) and isinstance(action.get("macros"), dict):
                    lists.append(action["macros"])
                    action = {k: v for k, v in action.items() if k != "macros"}
                rest.append(action)
            plain[key] = rest
        else:
            plain[key] = value
    if any(is_unresolved(written, substitute(written, macros), empty_defaults) for written in _strings(plain)):
        return True
    for node_macros in lists:
        handed = child_macros(macros, node_macros)
        # A name the list sets no longer comes from the screen's empty default.
        empty = empty_defaults - set(node_macros)
        for name, value in node_macros.items():
            if isinstance(value, str) and is_unresolved(value, handed[name], empty):
                return True
    return False


def is_unresolved(written: str, resolved: str, empty_defaults: set[str]) -> bool:
    """Whether ``resolved`` (``written`` substituted) still holds a macro or used one that took an empty default."""
    return "${" in resolved or "$(" in resolved or bool(macro_names(written) & empty_defaults)


# --- node set and channels ----------------------------------------------------------


def raw_channels(ntype: Any, props: dict[str, Any]) -> list[str]:
    """The PV channel strings a node's props name, as they stand (none for an embed or unmapped type)."""
    return [name for _, name in iter_channels(ntype, props)]


def _node_channels(ntype: Any, props: dict[str, Any]) -> list[str]:
    """The PV channels a node's (substituted) props name: trimmed, blanks dropped, nothing else dropped."""
    return [name.strip() for name in raw_channels(ntype, props) if name.strip()]


def _find_formula(formulas: Any, name: Any) -> dict[str, Any] | None:
    for formula in formulas if isinstance(formulas, list) else []:
        if isinstance(formula, dict) and formula.get("name") == name:
            return formula
    return None


def _bindings(formula: dict[str, Any] | None) -> list[str]:
    bindings = formula.get("bindings") if formula else None
    return [b for b in bindings.values() if isinstance(b, str)] if isinstance(bindings, dict) else []


def _rule_list(rules: Any) -> list[dict[str, Any]]:
    return [rule for rule in rules if isinstance(rule, dict)] if isinstance(rules, list) else []


def _rule_pv_names(rule: dict[str, Any]) -> list[str]:
    pvs = rule.get("pvs")
    names = [pv.get("name") for pv in pvs if isinstance(pv, dict)] if isinstance(pvs, list) else []
    return [name for name in names if isinstance(name, str)]


def _rule_channels(rules: Any, formulas: Any, macros: Macros) -> list[str]:
    out: list[str] = []
    for rule in _rule_list(rules):
        if "formula" in rule:
            out += [substitute(b, macros) for b in _bindings(_find_formula(formulas, rule["formula"]))]
        else:
            out += [substitute(name, macros) for name in _rule_pv_names(rule)]
    return [name.strip() for name in out if name.strip()]


class _Group:
    """One instance's PVs as the runtime's GroupBuilder adds them (dedupe is the caller's set)."""

    def __init__(self, pvs: set[str], formulas: Any, macros: Macros):
        self.pvs = pvs
        self.formulas = formulas
        self.macros = macros
        self.used: set[Any] = set()

    def add(self, raw: str) -> None:
        name = raw.strip()
        if not name or name.startswith(LOC_PREFIX) or has_macro(name):
            return
        if name.startswith(FORMULA_PREFIX):
            self.use_formula(name[len(FORMULA_PREFIX) :])
            return
        self.pvs.add(name)

    def use_formula(self, name: str) -> None:
        if name in self.used:
            return
        self.used.add(name)
        for binding in _bindings(_find_formula(self.formulas, name)):
            self.add(substitute(binding, self.macros))

    def rules(self, rules: Any) -> None:
        for rule in _rule_list(rules):
            if "formula" in rule:
                self.use_formula(rule["formula"])
            else:
                for name in _rule_pv_names(rule):
                    self.add(substitute(name, self.macros))


# --- loading embeds -------------------------------------------------------------------


def _as_tree(store: DraftStore | Tree) -> Tree:
    return StoreTree(store) if isinstance(store, DraftStore) else store


def _load(tree: Tree, path: str, listing: Collection[str] | None) -> dict[str, Any] | None:
    """The screen document at store path ``path``, or ``None`` when the walk cannot load one there."""
    if screen_key(path) is None or not exists(tree, path, listing):
        return None
    try:
        doc = json.loads(tree.read(path))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schemaVersion") not in SUPPORTED_VERSIONS:
        return None
    return doc


# --- the walk -------------------------------------------------------------------------


@dataclass(frozen=True)
class _Instance:
    doc: dict[str, Any]
    macros: Macros
    empty_defaults: set[str]
    depth: int
    key: str
    screen_ref: str
    chain: list[str]
    ancestors: list[str]
    hidden: bool


@dataclass(frozen=True)
class Visit:
    """One mounted node: the node as written, as expanded, and its instance's empty-defaulted macro names."""

    raw: dict[str, Any]
    node: ExpandedNode
    empty_defaults: set[str]


def props_of(node: dict[str, Any]) -> dict[str, Any]:
    """A node's base props as written, or ``{}`` when it carries none."""
    props = node.get("props")
    return props if isinstance(props, dict) else {}


_SHOWN, _HIDDEN, _UNDER_HIDDEN = 0, 1, 2

# What JavaScript's String.prototype.trim() removes: its white space and line terminators.
_JS_WHITESPACE = "\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_HIDING_TEXT = re.compile(r"false|no|0", re.IGNORECASE | re.ASCII)


def _base_visible(value: Any) -> bool:
    """Whether a node's substituted base ``visible`` shows it, as the runtime's ``baseVisible`` reads it.

    ``False`` hides it, and so does a text that reads ``false``, ``no`` or ``0`` once
    trimmed, in any case (``${SHOW=false}`` with ``SHOW`` unset); anything else shows it.
    """
    if isinstance(value, str):
        return _HIDING_TEXT.fullmatch(value.strip(_JS_WHITESPACE)) is None
    return value is not False


def _walk_mounted(root: Any, macros: Macros):
    """``(raw node, substituted props, state)`` for every node of one document, in document order.

    ``state`` is ``_SHOWN`` for a node the renderer walks, ``_HIDDEN`` for a node
    whose own base props hide it and ``_UNDER_HIDDEN`` for everything below one.
    """

    def walk(node: Any, chain: list[Any], state: int):
        if not isinstance(node, dict) or node.get("id") in chain:
            return
        props = _substitute_props(props_of(node), macros)
        if state != _SHOWN:
            state = _UNDER_HIDDEN
        elif not _base_visible(props.get("visible")):
            state = _HIDDEN
        yield node, props, state
        if not mounts_children(node.get("type")):
            return
        children = node.get("children")
        for child in children if isinstance(children, list) else []:
            yield from walk(child, [*chain, node.get("id")], state)

    yield from walk(root, [], _SHOWN)


_GROUP_TYPES = frozenset({"group", "group-box"})


def _shifted(node: dict[str, Any], dx: float, dy: float) -> dict[str, Any]:
    """``node`` and its subtree moved by (``dx``, ``dy``): IR children keep screen coordinates."""
    geometry = node.get("geometry") or {}
    out = {**node, "geometry": {**geometry, "x": geometry.get("x", 0) - dx, "y": geometry.get("y", 0) - dy}}
    children = node.get("children")
    if isinstance(children, list):
        out["children"] = [_shifted(child, dx, dy) if isinstance(child, dict) else child for child in children]
    return out


def select_group(doc: dict[str, Any], name: Any) -> dict[str, Any]:
    """``doc`` showing only its top-level group named ``name``; ``doc`` itself when there is none.

    The runtime's ``selectGroup`` (``embedGroup.ts``): an ``embedded-display`` whose
    ``group`` names a top-level ``group`` or ``group-box`` (by its ``name`` prop) shows
    only that group's children, moved so their bounding box starts at the top-left
    corner, the screen sized to that box and drawn on the group's background colour.
    The walk selects with the base ``group``, macro-substituted.
    """
    if not isinstance(name, str) or name == "":
        return doc
    root = doc.get("root")
    if not isinstance(root, dict):
        return doc
    top = root.get("children")
    group = next(
        (
            node
            for node in (top if isinstance(top, list) else [])
            if isinstance(node, dict) and node.get("type") in _GROUP_TYPES and props_of(node).get("name") == name
        ),
        None,
    )
    if group is None:
        return doc
    children = [child for child in group.get("children") or [] if isinstance(child, dict)]
    boxes = [child.get("geometry") or {} for child in children]
    own = group.get("geometry") or {}
    left = min((g.get("x", 0) for g in boxes), default=own.get("x", 0))
    top_y = min((g.get("y", 0) for g in boxes), default=own.get("y", 0))
    right = max((g.get("x", 0) + g.get("width", 0) for g in boxes), default=left)
    bottom = max((g.get("y", 0) + g.get("height", 0) for g in boxes), default=top_y)
    size = {"width": right - left, "height": bottom - top_y}
    background = props_of(group).get("backgroundColor")
    root_props = props_of(root)
    return {
        **doc,
        "metadata": {**(doc.get("metadata") or {}), "size": size},
        "root": {
            **root,
            "props": root_props if background is None else {**root_props, "backgroundColor": background},
            "geometry": {**(root.get("geometry") or {}), **size},
            "children": [_shifted(child, left, top_y) for child in children],
        },
    }


def _embed_slots(doc: dict[str, Any], macros: Macros, include_hidden: bool):
    """``(slot, node, file, node macros, hidden, group)`` per embed that names a file.

    ``slot`` is the runtime's embedOrder index: counted over the shown embeds
    and the hidden ones that reserve theirs, whatever ``include_hidden`` says.
    An embed under a hidden node has none (``None``). Hidden embeds are yielded
    only with ``include_hidden``.
    """
    index = 0
    for node, props, state in _walk_mounted(doc.get("root"), macros):
        if node.get("type") != EMBED_TYPE:
            continue
        file = _embed_file(node, props, macros)
        if file is None:
            continue
        slot = None
        if state != _UNDER_HIDDEN:
            slot = index
            index += 1
        if state != _SHOWN and not include_hidden:
            continue
        node_macros = props.get("macros")
        yield (
            slot,
            node,
            file,
            node_macros if isinstance(node_macros, dict) else None,
            state != _SHOWN,
            props.get("group"),
        )


def _embed_instance(
    parent: _Instance,
    slot: int | None,
    node: dict[str, Any],
    file: str,
    node_macros: dict[str, Any] | None,
    hidden: bool,
    ref: str,
    child: dict[str, Any],
) -> _Instance:
    """The instance an embed slot of ``parent`` mounts for the loaded ``child`` document."""
    passed = child_macros(parent.macros, node_macros)
    # A name stays empty-defaulted unless the embed sets it; a value the
    # embed authors non-empty that comes out empty took an empty default.
    authored = props_of(node).get("macros")
    authored = authored if isinstance(authored, dict) else {}
    inherited = {name for name in parent.empty_defaults if name not in (node_macros or {})}
    inherited |= {
        name for name, value in authored.items() if isinstance(value, str) and value != "" and passed.get(name) == ""
    }
    effective, child_empty = _resolve_screen_macros(child, passed)
    return _Instance(
        doc=child,
        macros=effective,
        empty_defaults=inherited | child_empty,
        depth=parent.depth + 1,
        key=f"{parent.key}/{'h' if slot is None else slot}:{node.get('id')}",
        screen_ref=ref,
        chain=[*parent.chain, file],
        ancestors=[*parent.ancestors, ref],
        hidden=parent.hidden or hidden,
    )


def _walk(
    doc: dict[str, Any],
    store: DraftStore | Tree,
    draft_id: str,
    macros: Macros | None,
    top_on_path: bool,
    pvs: set[str],
    *,
    include_hidden: bool = False,
    listing: Collection[str] | None = None,
    display_id: str = STATIC_DISPLAY_ID,
):
    tree = _as_tree(store)
    top_file = screen_path(draft_id)
    top_path = top_file if top_on_path else None
    provided = dict(macros or {})
    top_macros, top_empty = top_screen_macros(doc, provided, display_id)

    def path_of(ref: str) -> str:
        """The store path of a folded ref: as given with the top on the path, else joined to the top's directory."""
        return ref if top_on_path else join_ref(top_file, ref)

    def visit(instance: _Instance):
        current = instance.doc
        formulas = current.get("formulas")
        group = _Group(pvs, formulas, instance.macros)
        screen = draft_id if instance.key == "" else screen_key(path_of(instance.screen_ref))
        for raw, props, state in _walk_mounted(current.get("root"), instance.macros):
            if state != _SHOWN and not include_hidden:
                continue
            ntype = raw.get("type")
            channels = _node_channels(ntype, props)
            rule_channels = _rule_channels(raw.get("rules"), formulas, instance.macros)
            unresolved = _unresolved(props_of(raw), instance.macros, instance.empty_defaults)
            node: ExpandedNode = {
                "screen": screen or "",
                "instance": instance.key,
                "nodeId": raw.get("id"),
                "type": ntype,
                "props": props,
                "ruleChannels": rule_channels,
                "machineBound": any(not name.startswith(LOC_PREFIX) for name in [*channels, *rule_channels]),
                "macros": dict(instance.macros),
                "unresolvedMacro": unresolved,
                "hidden": instance.hidden or state != _SHOWN,
            }
            yield Visit(raw, node, instance.empty_defaults)
            for name in channels:
                group.add(name)
            group.rules(raw.get("rules"))

        if instance.depth + 1 > MAX_DEPTH:
            return
        children: list[_Instance] = []
        for slot, node, file, node_macros, node_hidden, group_name in _embed_slots(
            current, instance.macros, include_hidden
        ):
            ref = fold_ref(top_path, instance.chain, file)
            if ref in instance.ancestors:
                continue
            child = _load(tree, path_of(ref), listing)
            if child is None:
                continue
            child = select_group(child, group_name)
            children.append(_embed_instance(instance, slot, node, file, node_macros, node_hidden, ref, child))
        for child_instance in children:
            yield from visit(child_instance)

    yield from visit(
        _Instance(
            doc=doc,
            macros=top_macros,
            empty_defaults=top_empty,
            depth=0,
            key="",
            screen_ref=top_path or "",
            chain=[],
            ancestors=[normalize_path(top_path)] if top_path else [],
            hidden=False,
        )
    )


def expand(
    doc: dict[str, Any],
    store: DraftStore | Tree,
    draft_id: str,
    *,
    macros: Macros | None = None,
    top_on_path: bool = False,
    include_hidden: bool = False,
    listing: Collection[str] | None = None,
    display_id: str = STATIC_DISPLAY_ID,
) -> list[ExpandedNode]:
    """Every node the renderer mounts for ``doc`` (stored as ``draft_id``), per screen instance.

    ``top_on_path=False`` is the viewer's mode: the top document is not on the
    cycle path and embed refs resolve against its directory. ``True`` puts the
    top on the path as ``screens/<draft_id>.screen.json`` (the vectors'
    ``screenPath``-given mode). ``macros`` are the caller's values, taken
    verbatim over the screen's defaults; ``display_id`` is the built-in ``DID`` (the screen's ``metadata.title`` is ``DNAME``). ``include_hidden`` also lists the
    statically hidden nodes and what is under them (see the module text).
    ``store`` is a :class:`DraftStore` or a tree; with a ``listing``, an embed
    loads only when its exact path string is a member of it.
    """
    walk = _walk(
        doc,
        store,
        draft_id,
        macros,
        top_on_path,
        set(),
        include_hidden=include_hidden,
        listing=listing,
        display_id=display_id,
    )
    return [visit.node for visit in walk]


def expanded_pvs(
    doc: dict[str, Any],
    store: DraftStore | Tree,
    draft_id: str,
    *,
    macros: Macros | None = None,
    top_on_path: bool = False,
    listing: Collection[str] | None = None,
    display_id: str = STATIC_DISPLAY_ID,
) -> list[str]:
    """The PVs the runtime's collector lists for ``doc``, sorted (as JavaScript sorts) and unique.

    Prop channels of mounted, mapped nodes and rule PVs, trimmed; ``loc://``
    names, names with an unresolved macro and blanks dropped; a ``formula://`` name
    stands for the inputs of the formula it names (and of formulas those use),
    read from the declaring screen's formulas. Actions are not read, and a
    statically hidden node opens no subscription, so its channels are left out.
    """
    pvs: set[str] = set()
    for _ in _walk(doc, store, draft_id, macros, top_on_path, pvs, listing=listing, display_id=display_id):
        pass
    return sorted(pvs, key=lambda name: name.encode("utf-16-be"))


def visits(
    doc: dict[str, Any],
    store: DraftStore | Tree,
    draft_id: str,
    *,
    macros: Macros | None = None,
    include_hidden: bool = False,
    listing: Collection[str] | None = None,
    display_id: str = STATIC_DISPLAY_ID,
) -> Iterator[Visit]:
    """The walk :func:`expand` lists, in the viewer's mode, with each node's raw form beside it.

    A caller that judges what a node does (a write, a ref) reads the raw node
    for what was written and the expanded node for what it resolves to.
    """
    return _walk(
        doc,
        store,
        draft_id,
        macros,
        False,
        set(),
        include_hidden=include_hidden,
        listing=listing,
        display_id=display_id,
    )
