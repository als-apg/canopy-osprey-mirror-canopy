"""The brace finder of the macro scan and what one pass reads (the runtime's ``macros.scan.test.ts``).

The finder gives the closers Phoebus' ``findClosingBrace`` gives one opener at a time, for every
opener of a text together, reading the text a bounded number of times. A pass of the scan reads
each reference's name, not its whole body. Both are pinned by counting the characters read, not
by timing.
"""

import random

import pytest

from canopy_mcp import screens
from canopy_mcp.screens import has_macro, substitute, substitute_once

_CLOSER = {"(": ")", "{": "}"}


def _closing_brace_reference(text: str, open_: int) -> int:
    """The finder as it was: one opener, recursing into each nested one."""
    closer = _CLOSER.get(text[open_]) if 0 <= open_ < len(text) else None
    if closer is None:
        return -1
    i = open_ + 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 1
        elif c == closer:
            return i
        elif c in _CLOSER:
            i = _closing_brace_reference(text, i)
            if i < 0:
                return -1
        i += 1
    return -1


class _Counted(str):
    """A text that counts the characters read from it by index or slice."""

    reads = 0

    def __getitem__(self, key):
        item = super().__getitem__(key)
        _Counted.reads += len(item)
        return item


def _reads(call, text: str) -> int:
    _Counted.reads = 0
    call(_Counted(text))
    return _Counted.reads


_ALPHABET = ["$", "(", ")", "{", "}", "\\", "A", "=", "x"]


def test_the_finder_gives_the_one_opener_closer_at_every_index_of_generated_texts():
    for seed in range(1, 3001):
        rng = random.Random(seed)
        sample = "".join(rng.choice(_ALPHABET) for _ in range(1 + rng.randrange(40)))
        find = screens._brace_finder(sample)
        # Asked in a random order, so a remembered answer is checked as well.
        order = list(range(len(sample)))
        rng.shuffle(order)
        for open_ in order:
            assert find(open_) == _closing_brace_reference(sample, open_), (seed, sample, open_)


@pytest.mark.parametrize(
    "sample, open_, closer",
    [
        pytest.param("$(a{b(c)d}e)", 1, 11, id="nested of both kinds"),
        pytest.param("${a)b}", 1, 5, id="a closer of the other kind passed over"),
        pytest.param("$(a\\)b)", 1, 6, id="an escaped closer"),
        pytest.param("$(a\\\\)b)", 1, 5, id="an escaped backslash before the closer"),
        pytest.param("$(a(b)", 1, -1, id="an unclosed inner opener"),
        pytest.param("$x", 1, -1, id="not an opener"),
        pytest.param("$(", 2, -1, id="past the end"),
        pytest.param("($(", -1, -1, id="before the start"),
    ],
)
def test_the_finder_cases(sample, open_, closer):
    assert screens._brace_finder(sample)(open_) == closer
    assert _closing_brace_reference(sample, open_) == closer


def test_the_finder_reads_each_character_a_bounded_number_of_times_for_any_number_of_openers():
    # N unclosed `$(` and 4N: linear, where the one-opener scan read N²/2 characters.
    def every_opener(text: str) -> None:
        find = screens._brace_finder(text)
        for i in range(len(text)):
            find(i)

    small = _reads(every_opener, "$(" * 500 + "x")
    large = _reads(every_opener, "$(" * 2000 + "x")
    assert large / small < 4.5
    assert large < 10 * 4001


def test_deep_nesting_needs_no_call_stack_per_level():
    deep = "$(" * 50_000 + ")" * 50_000
    assert screens._brace_finder(deep)(1) == len(deep) - 1
    assert substitute(deep, {}) == deep
    assert substitute_once(deep, {}) == deep
    assert not has_macro(deep)
    defaults = "${x=" * 50_000 + "y" + "}" * 50_000
    assert substitute_once(defaults, {}) == "y"
    assert has_macro(defaults)


@pytest.mark.parametrize(
    "shape",
    [
        pytest.param(lambda n: "$(" * n, id="unclosed openers"),
        pytest.param(lambda n: "$(" * n + ")" * n, id="closed nesting"),
        pytest.param(lambda n: "$(A" * n + ")" * n, id="closed nesting of names"),
        pytest.param(lambda n: "${x=" * n + "y" + "}" * n, id="nested defaults"),
    ],
)
def test_one_pass_reads_the_text_a_bounded_number_of_times(shape):
    # A pass reads each reference's name, not its body: nested bodies would read N² characters.
    passes = [
        ("", lambda text: substitute_once(text, {})),
        ("", has_macro),
        (" $(A)", lambda text: substitute(text, {"A": "$(A)"})),
        (" $(A)", lambda text: screens._substitute_marked(screens._substitute_marked(text, {"A": "a"}), {})),
    ]
    for suffix, scan in passes:
        small = _reads(scan, shape(500) + suffix)
        large = _reads(scan, shape(2000) + suffix)
        assert 0 < small and large / small < 4.5, (suffix, small, large)


def test_the_scan_expands_as_before_around_unclosed_openers_escapes_and_nesting():
    unclosed = "$(" * 2000
    cycle = {"A": "$(A)"}
    assert substitute(f"{unclosed} $(B)", {"B": "b"}) == f"{unclosed} b"
    assert substitute(f"{unclosed} $(A)", cycle) == f"{unclosed} $(A)"
    assert substitute("\\$(B) $(P$(I)) ${X={y}}", {"B": "b", "I": "1", "P1": "p"}) == "$(B) p {y}"
    assert substitute_once(f"{unclosed} $(B)", {"B": "b"}) == f"{unclosed} b"
    assert not has_macro(unclosed)
    assert has_macro(f"{unclosed} $(B)")


def test_a_name_is_read_as_before_with_and_without_value_marks():
    start, end = screens._VALUE_START, screens._VALUE_END
    assert substitute("$(A=x)$(=x)$(A b=x)$(A=)", {}) == "x$(=x)$(A b=x)"
    assert substitute("$(A b)$(A)", {"A": "a", "A b": "no"}) == "$(A b)a"
    assert screens._substitute_marked(f"$(P{start}1{end})", {"P1": "p"}) == f"{start}p{end}"
    assert screens._substitute_marked(f"$({start}{end})", {"": "no"}) == f"$({start}{end})"
    assert screens._substitute_marked(f"$({start}={end})", {}) == f"$({start}={end})"
