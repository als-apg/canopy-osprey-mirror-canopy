"""The macro rules of the screen walk: defaults, macro lists, an embed's file and the built-in names.

The shared vectors pin the walk; these pin the rules of the runtime's ``macros.ts`` that its
vectors do not run: a reference with a default, the resolution of a macro list, the plain-path
rule for an embed's file, and ``DID`` / ``DNAME``. Names and files are invented.
"""

import json
from pathlib import Path

import pytest

from canopy_mcp import screens
from canopy_mcp.store import DraftStore
from canopy_mcp.screens import (
    has_macro,
    substitute,
    macro_names,
    child_macros,
    is_plain_screen_path,
)


def _screen(sid: str, *children, macros=None, title=None) -> dict:
    return {
        "schemaVersion": "1.0",
        "kind": "screen",
        "id": sid,
        "metadata": {"title": title or sid, "source": {"type": "hand-authored"}, "size": {"width": 10, "height": 10}},
        "macros": macros or [],
        "root": {"id": f"{sid}-root", "type": "absolute-canvas", "props": {}, "children": list(children)},
    }


def _w(nid: str, ntype: str, **props) -> dict:
    return {"id": nid, "type": ntype, "props": props}


def _put(root: Path, key: str, doc: dict) -> None:
    path = root / "screens" / f"{key}.screen.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _pvs(tmp_path: Path, top: dict, **kwargs) -> list[str]:
    return screens.expanded_pvs(top, DraftStore(tmp_path), "top", **kwargs)


# --- a reference with a default ---------------------------------------------------


def test_a_default_applies_only_when_the_name_has_no_value():
    assert substitute("${P=DEV:1}:X", {}) == "DEV:1:X"
    assert substitute("$(P=DEV:1):X", {}) == "DEV:1:X"
    assert substitute("$(P=DEV:1):X", {"P": "DEV:2"}) == "DEV:2:X"
    assert substitute("$(P=DEV:1):X", {"P": ""}) == ":X"
    assert substitute("$(VIS=)", {}) == ""


def test_a_default_is_substituted_and_may_nest_either_brace():
    assert substitute("$(A=$(B):x)", {"B": "b"}) == "b:x"
    assert substitute("${A=$(B)}", {}) == "$(B)"


def test_a_reference_with_an_invalid_name_stays_and_one_inside_it_is_substituted():
    assert substitute("$(echo ${X})", {"X": "1"}) == "$(echo 1)"
    assert substitute("$(P", {"P": "1"}) == "$(P"
    assert substitute("${constructor}", {}) == "${constructor}"


def test_a_reference_with_a_default_counts_as_a_macro_and_names_what_it_reads():
    assert has_macro("${P=1}")
    assert not has_macro("$ (P)")
    assert macro_names("${A=$(B)}:${C}") == {"A", "B", "C"}


def test_a_default_gives_a_pv_name_in_the_walk(tmp_path):
    top = _screen("top", _w("a", "pv-label", pv="${SYS=ring}:A"), _w("b", "pv-label", pv="${SYS=ring}:B"))
    assert _pvs(tmp_path, top, macros={"SYS": "booster"}) == ["booster:A", "booster:B"]
    assert _pvs(tmp_path, top) == ["ring:A", "ring:B"]
    nodes = screens.expand(top, DraftStore(tmp_path), "top")
    assert [n["unresolvedMacro"] for n in nodes if n["nodeId"] in ("a", "b")] == [False, False]


# --- re-scan, nested names, escapes (the runtime's macros.test.ts) ---------------------


def test_text_is_scanned_again_from_the_start_after_each_replacement():
    macros = {"A": "a", "B": "$(A)b", "C": "${B}c", "V": "$(W)", "W": "w"}
    assert substitute("$(C)", macros) == "abc"
    assert substitute("$(B)-$(A)", macros) == "ab-a"
    assert substitute("$(V)", macros) == "w"
    assert substitute("${A}", {"A": "${B}", "B": "now"}) == "now"


def test_a_name_built_of_references_resolves():
    assert substitute("$(P$(I))", {"I": "1", "P1": "one"}) == "one"
    assert substitute("${P${I}}", {"I": "2", "P2": "two"}) == "two"
    assert substitute("X:$(P$(I)):Y", {"I": "1", "P1": "one"}) == "X:one:Y"
    # A part that has no value yet stays, the rest resolved.
    assert substitute("$(P$(I))", {"I": "3"}) == "$(P3)"
    assert substitute("$(P$(I))", {}) == "$(P$(I))"
    # A value that is a piece of a reference completes it, as in Phoebus.
    assert substitute("${A}B)", {"A": "$(", "B": "b"}) == "b"


def test_an_escape_in_a_value_stays_text_after_the_rescan():
    assert substitute("$(A)", {"A": "\\$(B)", "B": "b"}) == "$(B)"


def test_a_reference_that_never_resolves_is_given_back_as_written_after_100_replacements():
    assert substitute("$(A)", {"A": "$(A)x"}) == "$(A)"
    assert substitute("<$(A)> $(B)", {"A": "$(B)", "B": "$(A)"}) == "<$(A)> $(B)"

    def chain(n: int) -> dict:
        return {f"M{i}": f"$(M{i + 1})" for i in range(n)}

    assert substitute("$(M0)", {**chain(99), "M99": "end"}) == "end"
    assert substitute("$(M0)", {**chain(100), "M100": "end"}) == "$(M0)"


def test_a_text_that_never_resolves_is_unescaped_when_given_back():
    assert substitute("\\$(M) $(A)", {"A": "$(A)x", "M": "m"}) == "$(M) $(A)"
    assert substitute("cost \\$5 $(A)", {"A": "$(A)x"}) == "cost $5 $(A)"


def test_a_text_is_given_back_as_written_when_a_replacement_grows_it_by_more_than_4096():
    # The growth is counted against the template: 4096 more characters resolve, 4097 do not.
    assert substitute("$(A)", {"A": "a" * 4100}) == "a" * 4100
    assert substitute("$(A)", {"A": "a" * 4101}) == "$(A)"
    assert substitute("\\$x $(A)", {"A": "a" * 4101}) == "$x $(A)"
    # A text that grows step by step stops at the step that crosses the bound.
    assert substitute("$(A)$(A)$(A)", {"A": "a" * 2000}) == "$(A)$(A)$(A)"


def _doubling_list(n: int) -> dict[str, str]:
    """``M0`` is ``x``, each later name two uses of the one before it: ``M<k>`` doubles to 2^k characters."""
    return {f"M{k}": "x" if k == 0 else f"$(M{k - 1})$(M{k - 1})" for k in range(n)}


def test_a_chain_of_doubling_defaults_stops_at_the_one_that_grows_past_the_bound():
    doc = _screen("s", macros=[{"name": name, "default": value} for name, value in _doubling_list(20).items()])
    out, _ = screens._resolve_screen_macros(doc, {})
    assert out["M12"] == "x" * 4096
    assert out["M13"] == "$(M12)$(M12)"
    assert out["M19"] == "$(M18)$(M18)"


def test_an_escaped_reference_is_text_without_its_backslash():
    assert substitute("\\$(M)", {"M": "m"}) == "$(M)"
    assert substitute("\\${M}", {"M": "m"}) == "${M}"
    assert substitute("$(M) \\$(M)", {"M": "m"}) == "m $(M)"
    assert substitute("pv:\\$(M)", {"M": "m"}) == "pv:$(M)"
    assert substitute("cost \\$5", {}) == "cost $5"
    # One backslash escapes; the escape removes one.
    assert substitute("\\\\$(M)", {"M": "m"}) == "\\$(M)"
    # In a default too.
    assert substitute("$(X=\\$(M))", {"M": "m"}) == "$(M)"


def test_a_list_value_is_unescaped_and_a_use_then_expands_it():
    handed = child_macros({"M": "m"}, {"A": "\\$(M)", "B": "x\\${M}"})
    assert substitute("${A}|${B}", handed) == "m|xm"


def test_a_name_is_ascii_word_characters_as_the_runtimes_regex_reads_it():
    # JavaScript's `\w` without the `u` flag: no letter beyond ASCII.
    assert substitute("$(Ä)", {"Ä": "x"}) == "$(Ä)"
    assert substitute("$(P$(I))", {"I": "é", "Pé": "x"}) == "$(Pé)"
    # Text outside the BMP is scanned past as the runtime scans its UTF-16 units.
    assert substitute("\U0001f600$(A)\U0001f600", {"A": "a"}) == "\U0001f600a\U0001f600"


def test_an_embed_file_is_expanded_once_with_no_escapes():
    assert screens.substitute_once("$(A)", {"A": "$(B)", "B": "b"}) == "$(B)"
    assert screens.substitute_once("\\$(A)", {"A": "a"}) == "\\a"
    assert screens.substitute_once("$(P$(I))", {"I": "1", "P1": "one"}) == "$(P1)"
    assert screens.substitute_once("${X=$(A)}", {"A": "a"}) == "a"


def test_a_brace_nested_past_the_interpreters_depth_is_scanned_without_raising():
    deep = "$(" * 1200
    assert substitute(deep, {}) == deep
    assert not has_macro(deep)
    assert macro_names(deep) == set()
    closed = "$(" * 1200 + "-" + ")" * 1200
    assert substitute(closed, {}) == closed
    defaults = "${A=" * 1200 + "x" + "}" * 1200 + ":${B}"
    assert screens.substitute_once(defaults, {"B": "b"}).endswith(":b")
    # Re-scanned, each default is one replacement: past 100 the text is given back as written.
    assert substitute(defaults, {"B": "b"}) == defaults


def test_a_default_is_substituted_where_it_stands_at_any_depth():
    def nested(levels: int) -> str:
        return "${A=" * levels + "${B}" + "}" * levels

    # One pass (an embed's file) reads a default in place, on a stack of closers.
    assert screens.substitute_once(nested(32), {"B": "b"}) == "b"
    assert screens.substitute_once(nested(33), {"B": "b"}) == "b"
    assert screens.substitute_once(nested(1200), {"B": "b"}) == "b"
    assert has_macro(nested(1200))
    # The re-scan takes each default as one replacement: past 100 the text is given back as written.
    assert substitute(nested(33), {"B": "b"}) == "b"
    assert substitute(nested(99), {"B": "b"}) == "b"
    assert substitute(nested(100), {"B": "b"}) == nested(100)


def test_a_brace_that_never_closes_is_no_reference():
    assert substitute("$(A{)", {"A": "1"}) == "$(A{)"
    assert substitute("$(A\\))", {}) == "$(A\\))"
    assert substitute("$(A=(b)c)", {}) == "(b)c"
    assert substitute("$(A=x)", {"A": "1"}) == "1"


def test_a_screen_nesting_braces_past_the_interpreters_depth_walks(tmp_path):
    braces = "$(" * 1200
    deep = _screen("top", _w("a", "pv-label", pv=braces), _w("b", "pv-label", pv="${A=" * 1200 + "${B}" + "}" * 1200))
    assert _pvs(tmp_path, deep) == [braces]
    nodes = screens.expand(deep, DraftStore(tmp_path), "top")
    assert [n["unresolvedMacro"] for n in nodes if n["nodeId"] in ("a", "b")] == [True, True]


# --- the macro list of an embed ------------------------------------------------------


def test_a_value_reads_the_list_before_the_parent():
    parent = {"SECTOR": "", "RACK": "R9"}
    listed = {"GC": "${SECTOR}:GC1", "PC": "$(SECTOR)S:PC1", "SPARE": "${RACK}:X", "SECTOR": "AB01"}
    assert child_macros(parent, listed) == {
        "SECTOR": "AB01",
        "RACK": "R9",
        "GC": "AB01:GC1",
        "PC": "AB01S:PC1",
        "SPARE": "R9:X",
    }


def test_chains_in_the_list_resolve_in_any_order():
    assert child_macros({}, {"A": "${B}a", "B": "${C}b", "C": "c"}) == {"A": "cba", "B": "cb", "C": "c"}


def test_the_name_being_defined_reads_the_parent():
    assert child_macros({"P": "DEV"}, {"P": "${P}:SUB"}) == {"P": "DEV:SUB"}
    assert child_macros({}, {"VIS": "$(VIS=false)"}) == {"VIS": "false"}
    assert child_macros({"VIS": "true"}, {"VIS": "$(VIS=false)"}) == {"VIS": "true"}


def test_a_cycle_in_the_list_ends_with_its_references_left():
    out = child_macros({}, {"A": "${B}x", "B": "${A}y"})
    assert has_macro(out["A"]) and has_macro(out["B"])


def test_a_doubling_list_stops_at_the_name_that_grows_past_the_bound():
    out = child_macros({}, _doubling_list(20))
    assert out["M12"] == "x" * 4096
    assert out["M13"] == "$(M12)$(M12)"
    assert out["M19"] == "$(M18)$(M18)"
    # What a use of a stopped name gives is bounded the same way.
    assert substitute("$(M13)", out) == "$(M13)"


def test_a_list_of_an_embed_reads_its_own_names_in_the_walk(tmp_path):
    _put(tmp_path, "leaf", _screen("leaf", _w("l", "pv-label", pv="${GC}")))
    top = _screen(
        "top",
        _w("e", "embedded-display", file="leaf.screen.json", macros={"GC": "${SECTOR}:GC1", "SECTOR": "AB01"}),
        macros=[{"name": "SECTOR", "default": ""}],
    )
    nodes = screens.expand(top, DraftStore(tmp_path), "top")
    embed = next(n for n in nodes if n["nodeId"] == "e")
    # prop substitution leaves the list as written; the node is not flagged for names the list resolves
    assert embed["props"]["macros"] == {"GC": "${SECTOR}:GC1", "SECTOR": "AB01"}
    assert embed["unresolvedMacro"] is False
    assert _pvs(tmp_path, top) == ["AB01:GC1"]


def test_a_list_value_nobody_defines_flags_the_embed(tmp_path):
    _put(tmp_path, "leaf", _screen("leaf", _w("l", "pv-label", pv="${GC}")))
    top = _screen("top", _w("e", "embedded-display", file="leaf.screen.json", macros={"GC": "${NOBODY}:GC1"}))
    embed = next(n for n in screens.expand(top, DraftStore(tmp_path), "top") if n["nodeId"] == "e")
    assert embed["unresolvedMacro"] is True
    assert _pvs(tmp_path, top) == []


def test_the_macros_of_an_open_display_action_are_left_as_written(tmp_path):
    action = {"type": "open_display", "file": "${F}.screen.json", "macros": {"A": "${S}:X", "S": "AB01"}}
    top = _screen("top", _w("b", "regular-button", actions=[action, {"type": "write_pv", "pvName": "${S}:Y"}]))
    node = next(
        n for n in screens.expand(top, DraftStore(tmp_path), "top", macros={"F": "f", "S": ""}) if n["nodeId"] == "b"
    )
    assert node["props"]["actions"] == [
        {"type": "open_display", "file": "f.screen.json", "macros": {"A": "${S}:X", "S": "AB01"}},
        {"type": "write_pv", "pvName": ":Y"},
    ]
    assert node["unresolvedMacro"] is False


# --- the file of an embed ---------------------------------------------------------


def _embedding(tmp_path: Path, file: str, macros=None, **given) -> list[str]:
    _put(tmp_path, "leaf", _screen("leaf", _w("l", "pv-label", pv="LEAF")))
    _put(tmp_path, "sub/leaf", _screen("leaf", _w("l", "pv-label", pv="SUBLEAF")))
    props = {"file": file}
    if macros is not None:
        props["macros"] = macros
    top = _screen("top", _w("e", "embedded-display", **props))
    return _pvs(tmp_path, top, macros=given)


def test_the_file_reads_the_macros_of_the_node_over_the_parents(tmp_path):
    assert _embedding(tmp_path, "${DIR}leaf.screen.json", {"DIR": "sub/"}, DIR="") == ["SUBLEAF"]
    assert _embedding(tmp_path, "${DIR}leaf.screen.json", {"DIR": "${BASE}/"}, BASE="sub") == ["SUBLEAF"]
    assert _embedding(tmp_path, "${NAME=leaf}.screen.json") == ["LEAF"]


def test_a_file_written_with_a_macro_is_followed_only_as_a_plain_path(tmp_path):
    for root in ("sub/leaf.screen.json", "/leaf.screen.json", "leaf.screen.json"):
        assert _embedding(tmp_path, "${ROOT}", None, ROOT=root) != [], root
    refused = [
        "https://host/leaf.screen.json",
        "https:/leaf.screen.json",
        "file:leaf.screen.json",
        "//host/leaf.screen.json",
        "/\\host/leaf.screen.json",
        "sub\\leaf.screen.json",
        "./https:/leaf.screen.json",
        "x/../https:/leaf.screen.json",
        "./x/../https:/leaf.screen.json",
        "./file:leaf.screen.json",
        # a value may hold no dot segment, not even a harmless one
        "./sub/leaf.screen.json",
        "../screens/leaf.screen.json",
        "sub/../leaf.screen.json",
    ]
    for root in refused:
        assert _embedding(tmp_path, "${ROOT}", None, ROOT=root) == [], root


def test_a_scheme_behind_a_dot_segment_is_a_url_once_folded(tmp_path):
    for root in ("./https:", "x/../https:", "./x/../https:", "../https:"):
        assert _embedding(tmp_path, "${ROOT}/leaf.screen.json", None, ROOT=root) == [], root
    assert _embedding(tmp_path, "${ROOT}/leaf.screen.json", None, ROOT="sub") == ["SUBLEAF"]
    for root in ("./sub", "../screens/sub", "sub/."):
        assert _embedding(tmp_path, "${ROOT}/leaf.screen.json", None, ROOT=root) == [], root


def test_a_file_written_without_a_macro_is_not_judged_by_this_rule(tmp_path):
    # An embed with no macro in its file is resolved like any ref: it lands under screens/ or not at all.
    assert _embedding(tmp_path, "leaf.screen.json") == ["LEAF"]
    assert _embedding(tmp_path, "./leaf.screen.json") == ["LEAF"]


# The runtime's isPlainScreenPath, case for case: every case of its collectPVs.test.ts, then
# cases that pin the URL parser's reading (each checked against the runtime's function).
PLAIN_PATH_PARITY = [
    # collectPVs.test.ts
    ("a/https:/x", True),
    ("a\\..\\https:/x", False),
    ("\\\t\\evil.example/x.json", False),
    ("/\n/evil.example/x.json", False),
    ("\u0001\\\\evil.example/x.json", False),
    ("\u0001//evil.example/x.json", False),
    ("//evil.example/x.json", False),
    ("\\\\evil.example/x.json", False),
    ("a\\b.screen.json", False),
    ("a\u007f/b.screen.json", False),
    ("a b.screen.json", False),
    ("JaVaScRiPt:alert(1)", False),
    # a scheme once the dot segments fold, a leading `..` included
    ("../https:/x", False),
    ("../../https:/x", False),
    ("./a:leaf", False),
    ("x/../a:leaf", False),
    ("%2e%2e/a:leaf", False),
    ("/a:leaf", False),
    # a scheme as written, even when a later `..` would fold it away
    ("a:b/../c", False),
    ("a:leaf", False),
    ("http://host/leaf", False),
    ("data:,x", False),
    # the base's own scheme without a host is a path on the base
    ("https:/../x", True),
    ("https:x", False),
    # a host: only the base's own keeps the origin
    ("//host/leaf", False),
    ("///host/leaf", False),
    ("//x.invalid/leaf", True),
    ("//X.INVALID:443/leaf", False),
    ("//u@x.invalid/leaf", True),
    ("//x.invalid:80/leaf", False),
    ("//:443/leaf", False),
    ("https://x.invalid/../leaf", False),
    ("blob:https://x.invalid/../../leaf", True),
    ("blob:https://host/leaf", False),
    ("blob:leaf", False),
    # paths
    (" leaf.screen.json", False),
    ("leaf.screen.json", True),
    ("./sub/leaf.screen.json", True),
    ("../sub/leaf.screen.json", True),
    ("/sub/leaf.screen.json", True),
    ("sub/a:b.screen.json", True),
    ("sub/../leaf.screen.json", True),
    ("leaf.screen.json?x=a:b", True),
    ("", True),
]


@pytest.mark.parametrize("ref, plain", PLAIN_PATH_PARITY)
def test_the_plain_path_rule_is_the_runtimes(ref, plain):
    assert is_plain_screen_path(ref) is plain


_F = "${F}"
_ROOT = "${ROOT}/panel.screen.json"
_SHARED = "../shared/${NAME}.screen.json"
# The runtime's embedFile, case for case from its collectPVs.test.ts: (the node's file as
# written, the substituted props, the instance's macros, the file it loads or None).
EMBED_FILE_PARITY = [
    ("a.screen.json", {"file": 7}, {}, None),
    ("$(K).screen.json", {"file": "b.screen.json"}, {"K": "b"}, "b.screen.json"),
    ("", {"file": ""}, {}, None),
    *[
        (_ROOT, {"file": f"{root}/panel.screen.json"}, {"ROOT": root}, None)
        for root in ("./https:", "x/../https:", "../https:", "./x")
    ],
    (_ROOT, {"file": "x/panel.screen.json"}, {"ROOT": "x"}, "x/panel.screen.json"),
    *[
        (_F, {"file": value}, {"F": value}, None)
        for value in (
            "\\\t\\evil.example/x.json",
            "/\n/evil.example/x.json",
            "\u0001\\\\evil.example/x.json",
            "\u0001//evil.example/x.json",
            "//evil.example/x.json",
            "\\\\evil.example/x.json",
            "a\\b.screen.json",
            "a\u007f/b.screen.json",
            "a b.screen.json",
            "JaVaScRiPt:alert(1)",
        )
    ],
    *[
        (_ROOT, {"file": f"{root}/panel.screen.json"}, {"ROOT": root}, None)
        for root in ("../x", "x/../../y", "%2e%2e/x", "%2E%2E/x", ".%2E/x")
    ],
    ("../${D}/panel.screen.json", {"file": "../lib/panel.screen.json"}, {"D": "lib"}, "../lib/panel.screen.json"),
    ("../${D}/panel.screen.json", {"file": "../../panel.screen.json"}, {"D": ".."}, None),
    ("../lib/panel.screen.json", {"file": "../lib/panel.screen.json"}, {}, "../lib/panel.screen.json"),
    *[
        (_SHARED, {"file": f"../shared/{name}.screen.json"}, {"NAME": name}, None)
        for name in ("x/../../y", "..%2F..", "%2E%2e/secret", "a%5Cb", "./x")
    ],
    (_SHARED, {"file": "../shared/magnet.screen.json"}, {"NAME": "magnet"}, "../shared/magnet.screen.json"),
    (_SHARED, {"file": "../shared/sub/magnet.screen.json"}, {"NAME": "sub/magnet"}, "../shared/sub/magnet.screen.json"),
    ("${DIR}/panel.screen.json", {"file": "/panel.screen.json"}, {"DIR": ""}, None),
    ("lib/${NAME}", {"file": "lib/"}, {"NAME": ""}, "lib/"),
    ("a/%2${X}%2e/panel.screen.json", {"file": "a/%2e%2e/panel.screen.json"}, {"X": "e"}, None),
    ("a/.${X}/panel.screen.json", {"file": "a/../panel.screen.json"}, {"X": "."}, None),
    ("${A}/panel.screen.json", {"file": "${B}/panel.screen.json"}, {"A": "${B}", "B": ".."}, None),
    # a value that holds the marks the check reads
    (_F, {"file": "a\ue000b"}, {"F": "a\ue000b"}, None),
]


def _twice(template: str, macros: dict, file):
    """A case of the runtime's "a file expanded twice": the base file is the template substituted once."""
    return (template, {"file": substitute(template, macros)}, macros, file)


# collectPVs.test.ts, "a file expanded twice": the second pass expands only what a value
# names whole, never a reference assembled from pieces or a default inside a value.
EMBED_FILE_PARITY += [
    _twice("${A}{B}/panel.screen.json", {"A": "$", "B": ".."}, None),
    _twice("${A}B}/panel.screen.json", {"A": "${", "B": ".."}, None),
    _twice("${A}B)/panel.screen.json", {"A": "$(", "B": ".."}, None),
    _twice("${A}(B)/panel.screen.json", {"A": "$", "B": ".."}, None),
    _twice("${A}{B}/panel.screen.json", {"A": "$", "B": "%2E%2e"}, None),
    _twice("${A}{B}/panel.screen.json", {"A": "$", "B": "a\\b"}, None),
    _twice("/${A}{B}/panel.screen.json", {"A": "$", "B": "/evil.example"}, None),
    _twice("${A}{B}/panel.screen.json", {"A": "$", "B": "https://evil.example"}, None),
    _twice("${A}/panel.screen.json", {"A": "${B=..}"}, None),
    _twice("${A}/panel.screen.json", {"A": "$(B=../x)"}, None),
    _twice("${A}/panel.screen.json", {"A": "$(B)", "B": ".."}, None),
    _twice("${A}.screen.json", {"A": "Sector(3)"}, None),
    _twice("${A}.screen.json", {"A": "x{y}"}, None),
    _twice("${A}/panel.screen.json", {"A": "${B}", "B": "${C}", "C": "x"}, None),
    _twice("${A}", {"A": "${L}/$(M).screen.json", "L": "lib", "M": "leaf"}, "lib/leaf.screen.json"),
    _twice("${A}.screen.json", {"A": "magnet", "DESC": "Sector (3) ${X}"}, "magnet.screen.json"),
    _twice("${F=shared/x}/panel.screen.json", {}, "shared/x/panel.screen.json"),
    _twice("../${F=shared}/panel.screen.json", {}, "../shared/panel.screen.json"),
    _twice("${F=../x}/panel.screen.json", {}, None),
    _twice("${F=%2e%2E}/panel.screen.json", {}, None),
    _twice("${F=x/./y}/panel.screen.json", {}, None),
    _twice("../../${N}/./panel.screen.json", {"N": "a/b"}, "../../a/b/./panel.screen.json"),
    # A file has no escapes: the backslash stays and refuses it.
    _twice("\\$(A)/panel.screen.json", {"A": "x"}, None),
    _twice("\\${A}/panel.screen.json", {"A": ".."}, None),
    _twice("${A}$(B)/panel.screen.json", {"A": "x\\", "B": ".."}, None),
]


@pytest.mark.parametrize("written, props, macros, file", EMBED_FILE_PARITY)
def test_the_file_of_an_embed_is_the_runtimes(written, props, macros, file):
    node = {"id": "e", "type": "embedded-display", "props": {"file": written}}
    assert screens._embed_file(node, props, macros) == file


# collectPVs.test.ts, "a file a rule gives": a rule's output may come from live data (a formula
# rule); only the text the screen itself writes (the node's `file`, a rule's default and arm
# values) keeps its own dot segments. Whatever else a rule gives is read as a macro value is: a
# plain path, no dot segment, nothing to expand.
def _ladder(values: list) -> dict:
    return {
        "id": "r",
        "name": "r",
        "targetProperty": "file",
        "default": "a.screen.json",
        "pvs": [{"name": "SEL", "trigger": True}],
        "conditions": [{"expression": f"{{0}} == {i}", "value": value} for i, value in enumerate(values)],
    }


_FORMULA_RULE = {"id": "f", "name": "f", "targetProperty": "file", "default": "a.screen.json", "formula": "PICK"}


def _given(file: str, rule: dict = _FORMULA_RULE, macros: dict | None = None) -> str | None:
    node = {"id": "e", "type": "embedded-display", "props": {"file": "a.screen.json"}, "rules": [rule]}
    return screens._embed_file(node, {"file": file}, macros or {})


@pytest.mark.parametrize(
    "file",
    [
        pytest.param("//evil.example/x.json", id="another host"),
        pytest.param("https://evil.example/x.json", id="a scheme"),
        pytest.param("https:evil.example/x.json", id="a scheme with no slashes"),
        pytest.param("data:application/json,{}", id="a data URL"),
        pytest.param("../../../etc/x.json", id="a climb above the screens"),
        pytest.param("sub/../../x.json", id="a climb inside the path"),
        pytest.param("%2e%2E/x.json", id="an encoded climb"),
        pytest.param("./x.json", id="a dot segment"),
        pytest.param("a\\..\\x.json", id="a backslash"),
        pytest.param("a%2fb.screen.json", id="an encoded slash"),
        pytest.param("a%5Cb.screen.json", id="an encoded backslash"),
        pytest.param("a\nb.screen.json", id="a control character"),
        pytest.param("a b.screen.json", id="a space"),
        pytest.param("${A}/x.json", id="a reference to expand"),
    ],
)
def test_a_file_a_rule_gives_from_data_is_refused(file):
    assert _given(file, _FORMULA_RULE, {"A": "lib"}) is None


@pytest.mark.parametrize("file", ["b.screen.json", "sub/b.screen.json", "/sub/b.screen.json"])
def test_a_plain_file_a_rule_gives_from_data_is_taken(file):
    assert _given(file) == file


_S, _E = screens._VALUE_START, screens._VALUE_END


# A file from data that carries the value marks itself must not split into several plain
# values with the path between them outside every mark.
@pytest.mark.parametrize(
    "file",
    [
        pytest.param(f"x{_E}/../../../{_S}y", id="a climb between marks"),
        pytest.param(f"x{_E}/%2e%2E/{_S}y", id="an encoded climb between marks"),
        pytest.param(f"x{_E}/./{_S}y", id="a dot segment between marks"),
        pytest.param(f"x{_E}/a%2fb/{_S}y", id="an encoded slash between marks"),
        pytest.param(f"x{_E}/a%5Cb/{_S}y", id="an encoded backslash between marks"),
        pytest.param(f"a{_S}b.screen.json", id="a start mark"),
        pytest.param(f"a{_E}b.screen.json", id="an end mark"),
        pytest.param(f"{_S}a{_E}.screen.json", id="a balanced pair"),
    ],
)
def test_a_file_from_data_that_carries_the_value_marks_is_refused(file):
    assert _given(file) is None


@pytest.mark.parametrize(
    "template",
    [
        pytest.param(f"${{D}}{_E}/../{_S}x.json", id="a climb between marks"),
        pytest.param(f"{_S}${{D}}{_E}/x.json", id="a reference between marks"),
        pytest.param(f"${{D}}/{_S}x.json", id="a start mark"),
        pytest.param(f"${{D}}/{_E}x.json", id="an end mark"),
    ],
)
def test_a_value_mark_the_screen_writes_beside_a_macro_is_refused(template):
    assert _under_rescan(template, {"D": "lib"}) is None


def test_a_value_mark_in_a_file_with_no_macro_is_refused_too():
    assert _under_rescan(f"a{_S}b{_E}.screen.json", {}) is None
    assert _under_rescan(f"x{_E}/../{_S}y.screen.json", {}) is None
    assert _given(f"x{_E}/../{_S}y", _ladder([f"x{_E}/../{_S}y"])) is None


def test_a_rule_arm_keeps_its_own_dot_segments_as_the_nodes_own_file():
    assert _given("../sibling/x.screen.json", _ladder(["../sibling/x.screen.json"])) == "../sibling/x.screen.json"
    assert _given("${D}/x.screen.json", _ladder(["${D}/x.screen.json"]), {"D": "lib"}) == "lib/x.screen.json"
    assert _given("${D}/x.screen.json", _ladder(["${D}/x.screen.json"]), {"D": ".."}) is None
    # A rule's default is text the screen writes too.
    assert _given("../a.screen.json", {**_FORMULA_RULE, "default": "../a.screen.json"}) == "../a.screen.json"
    # A value is compared as the runtime's String() reads it: a list joins with commas.
    assert _given("../x.screen.json", _ladder([["../x.screen.json"]])) == "../x.screen.json"
    assert _given("../a,b", _ladder([["../a", "b"]])) == "../a,b"
    # Only a rule that sets `file` writes it.
    assert _given("../x.screen.json", {**_ladder(["../x.screen.json"]), "targetProperty": "text"}) is None


def test_a_host_a_scheme_or_a_backslash_the_screen_writes_itself_is_refused():
    def authored(file: str) -> str | None:
        return screens._embed_file({"id": "e", "type": "embedded-display", "props": {"file": file}}, {"file": file}, {})

    assert authored("//evil.example/x.json") is None
    assert authored("https://evil.example/x.json") is None
    assert authored("a\\x.json") is None
    assert authored("../../../above.screen.json") == "../../../above.screen.json"
    assert authored("/screens/ls/sub/leaf.screen.json") == "/screens/ls/sub/leaf.screen.json"


def test_an_escape_in_a_declared_default_is_removed_and_a_use_expands_what_it_leaves():
    doc = _screen("s", macros=[{"name": "S", "default": "\\$(M)"}])
    macros, _ = screens._resolve_screen_macros(doc, {"M": "m"})
    assert substitute("${S}", macros) == "m"
    # With no M, the use keeps the reference the escape left.
    assert substitute("${S}", screens._resolve_screen_macros(doc, {})[0]) == "$(M)"


# collectPVs.test.ts, "a file under re-scan, nested names and escapes": text is scanned again
# after each replacement, a file is not. Whatever the macros give the base `file`, the embed
# expands the template itself, in two passes of one replacement each, and checks every value.
def _under_rescan(template: str, macros: dict, listed: dict | None = None) -> str | None:
    props = {"file": template} if listed is None else {"file": template, "macros": listed}
    node = {"id": "e", "type": "embedded-display", "props": props}
    return screens._embed_file(node, screens._substitute_props(props, macros), macros)


@pytest.mark.parametrize(
    "template, macros",
    [
        pytest.param("${A}${B}/panel.screen.json", {"A": "$(", "B": "B)"}, id="a reference from two values"),
        pytest.param("${A}${B}/x.json", {"A": "${", "B": "C}", "C": ".."}, id="a reference from two values, braces"),
        pytest.param("${A}${B}/x.json", {"A": "$", "B": "{C}", "C": ".."}, id="a value that becomes a reference"),
        pytest.param("${A}/x.json", {"A": "$(B)", "B": "$(C)", "C": "y"}, id="a value naming a value naming a value"),
        pytest.param("${A}C)/x.json", {"A": "$(", "C": ".."}, id="a reference a re-scan completes"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": ".."}, id="a nested name whose value climbs"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "%2e%2E"}, id="a nested name whose value is encoded"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "a%2fb"}, id="a nested name with an encoded slash"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "a%5Cb"}, id="a nested name with an encoded backslash"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": ""}, id="a nested name with an empty value"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "//evil.example"}, id="a nested name naming a host"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "https://evil.example"}, id="a nested name naming a scheme"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "a\\b"}, id="a nested name with a backslash"),
        pytest.param("$(P$(I))/x.json", {"I": "1", "P1": "$(Q)", "Q": ".."}, id="a nested name naming another"),
        pytest.param("$(P$(I))/x.json", {"I": ")/..", "P": "p"}, id="an index that closes the name"),
        pytest.param("${A}/x.json", {"A": "\\$(B)", "B": ".."}, id="an escaped reference a value un-escapes"),
        pytest.param("${A}$(B)/x.json", {"A": "\\", "B": "b"}, id="a backslash a value puts before a reference"),
        # Beyond the runtime's cases (each checked against its embedFile): an index that opens
        # a default; the default the template then reads ends inside a marked value.
        pytest.param("$(P$(I))/x.json", {"I": "=.."}, id="an index that opens a default"),
        pytest.param("$(P$(I))/x.json", {"I": "=a", "P": ".."}, id="an index that opens a default, name set"),
        pytest.param("$(P$(I))/x.json", {"I": "=a"}, id="an index whose default ends inside the value"),
    ],
)
def test_a_file_under_rescan_refuses(template, macros):
    assert _under_rescan(template, macros) is None


@pytest.mark.parametrize(
    "listed, macros",
    [
        pytest.param({"F": "\\$(B)"}, {"B": ".."}, id="an escape the list un-escapes"),
        pytest.param({"A": "$", "F": "${A}{B}"}, {"B": ".."}, id="a reference the list assembles"),
        pytest.param({"F": "${D}", "D": ".."}, {}, id="a forward reference in the list"),
        pytest.param({"F": "$(P$(I))", "I": "1"}, {"P1": "%2e%2e"}, id="a nested name in the list"),
    ],
)
def test_a_file_under_rescan_refuses_a_node_macro_list(listed, macros):
    assert _under_rescan("${F}/x.json", macros, listed) is None


def test_a_file_under_rescan_takes_a_nested_name_with_a_plain_value():
    assert _under_rescan("$(P$(I))/x.json", {"I": "1", "P1": "lib"}) == "lib/x.json"
    assert _under_rescan("../${P${I}}/x.json", {"I": "2", "P2": "a/b"}) == "../a/b/x.json"
    assert _under_rescan("$(P$(I))/x.json", {"I": "=a", "P": "b"}) == "b/x.json"


# --- the screen an open_display action opens (the runtime's openDisplayTarget) ----------


def test_an_opened_display_gets_the_callers_macros_with_the_list_over_them():
    target = screens.open_display_target(
        {"file": "a.bob", "macros": {"DEV": "M2", "MOTOR": "${P}:M"}}, {"P": "LI21", "DEV": "M1", "REPOS": "/r"}
    )
    assert target == ("a.bob", {"P": "LI21", "DEV": "M2", "REPOS": "/r", "MOTOR": "LI21:M"})


def test_an_opened_display_hands_on_the_callers_macros_two_levels_down():
    _, top = screens.open_display_target({"file": "b.bob", "macros": {"B": "1"}}, {"REPOS": "/r"})
    _, nxt = screens.open_display_target({"file": "c.bob"}, top)
    assert nxt == {"REPOS": "/r", "B": "1"}


def test_an_opened_display_gets_the_callers_declared_defaults():
    caller = _screen("s", macros=[{"name": "P", "default": "X"}, {"name": "S", "default": "${P}:1"}])
    macros, _ = screens.top_screen_macros(caller, {}, "WD1")
    assert screens.open_display_target({"file": "b.bob"}, macros)[1] == {"P": "X", "S": "X:1"}


def test_a_chain_of_opens_keeps_the_union_of_its_names():
    a = _screen("a", macros=[{"name": "P", "default": "X"}])
    b = _screen("b", macros=[{"name": "Q", "default": "Y"}])
    handed: dict = {}
    names: set[str] = set()
    for hop in range(6):
        effective, _ = screens.top_screen_macros(a if hop % 2 == 0 else b, handed, f"WD{hop}")
        _, handed = screens.open_display_target({"file": "next.bob", "macros": {"N": f"{hop}"}}, effective)
        names |= set(handed)
    assert sorted(names) == ["N", "P", "Q"]
    assert handed == {"P": "X", "Q": "Y", "N": "5"}


def test_an_opened_display_never_gets_the_callers_display_id_and_name():
    action = {"type": "open_display", "file": "${DNAME}.bob", "macros": {"ID": "$(DID)"}}
    # The file reads the caller's (Phoebus expands it with the source widget's).
    assert screens.open_display_target(action, {"P": "LI21", "DID": "WD3", "DNAME": "Main"}) == (
        "Main.bob",
        {"P": "LI21", "ID": "$(DID)"},
    )


# --- the built-in names ----------------------------------------------------------------


def test_did_and_dname_are_given_to_the_top_screen_and_its_embeds(tmp_path):
    _put(
        tmp_path,
        "leaf",
        _screen("leaf", _w("l", "pv-label", pv="loc://${DID}_${DNAME}"), _w("m", "pv-label", pv="${DID}:X")),
    )
    top = _screen("top", _w("e", "embedded-display", file="leaf.screen.json"), title="Main panel")
    nodes = screens.expand(top, DraftStore(tmp_path), "top")
    leaf = {n["nodeId"]: n for n in nodes if n["screen"] == "leaf"}
    assert leaf["l"]["props"]["pv"] == f"loc://{screens.STATIC_DISPLAY_ID}_Main panel"
    assert leaf["l"]["macros"]["DNAME"] == "Main panel"
    assert leaf["m"]["unresolvedMacro"] is False
    # a local variable is no subscription; the machine channel it prefixes is
    assert _pvs(tmp_path, top) == [f"{screens.STATIC_DISPLAY_ID}:X"]


def test_the_id_is_the_same_in_every_walk_unless_one_is_given(tmp_path):
    top = _screen("top", _w("m", "pv-label", pv="${DID}:X"))
    assert _pvs(tmp_path, top) == _pvs(tmp_path, top) == ["WD1:X"]
    assert _pvs(tmp_path, top, display_id="WD7") == ["WD7:X"]


def test_the_built_ins_win_over_a_declared_or_given_macro(tmp_path):
    top = _screen(
        "top",
        _w("m", "pv-label", pv="${DID}${DNAME}"),
        macros=[{"name": "DID", "default": ""}, {"name": "DNAME", "default": "declared"}],
        title="T",
    )
    (node,) = [
        n for n in screens.expand(top, DraftStore(tmp_path), "top", macros={"DNAME": "given"}) if n["nodeId"] == "m"
    ]
    assert node["props"]["pv"] == "WD1T"
    assert node["unresolvedMacro"] is False


# --- what the library report takes from the walk -------------------------------------


def _library_report(tmp_path: Path, **docs: dict) -> dict:
    from canopy_mcp import report

    for key, doc in docs.items():
        _put(tmp_path, key, doc)
    return report.report_for_tree(tmp_path, served_at="library")


def test_an_open_display_row_names_the_file_the_action_opens(tmp_path):
    action = {
        "type": "open_display",
        "file": "${TARGET}.screen.json",
        "macros": {"TARGET": "${BASE}-view", "BASE": "pump"},
    }
    document = _library_report(
        tmp_path,
        main=_screen("main", _w("b", "regular-button", actions=[action])),
        **{"pump-view": _screen("pump-view")},
    )
    (row,) = document["openDisplays"]
    assert (row["file"], row["target"]) == ("pump-view.screen.json", "pump-view")
    main = next(screen for screen in document["screens"] if screen["id"] == "main")
    assert main["unresolvedRefs"] == []


def test_the_built_in_names_are_no_macro_a_url_sets(tmp_path):
    document = _library_report(
        tmp_path,
        main=_screen("main", _w("l", "pv-label", pv="${DID}:${SIDE}"), macros=[{"name": "SIDE", "default": "A"}]),
    )
    main = next(screen for screen in document["screens"] if screen["id"] == "main")
    assert [m["name"] for m in main["urlMacros"]] == ["SIDE"]


def test_a_scrollbar_is_a_write_binding_of_its_channel(tmp_path):
    document = _library_report(tmp_path, main=_screen("main", _w("s", "pv-scrollbar", pv="DEV:SET")))
    assert [(r["kind"], r["pvResolved"]) for r in document["writeBindings"]] == [("pv-scrollbar", "DEV:SET")]
