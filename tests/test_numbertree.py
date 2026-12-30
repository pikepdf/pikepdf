# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

import pytest

import pikepdf
from pikepdf import Array, Dictionary, Name, NumberTree, Pdf

# pylint: disable=redefined-outer-name


@pytest.fixture
def pagelabels_pdf():
    with Pdf.new() as pdf:
        for _ in range(5):
            pdf.add_blank_page()
        pdf.Root.PageLabels = pdf.make_indirect(
            Dictionary(
                Nums=Array(
                    [
                        0,  # new label rules begin at index 0
                        Dictionary(S=Name.r),  # use lowercase roman numerals, until...
                        2,  # new label rules begin at index 2
                        Dictionary(
                            S=Name.D, St=42, P='Prefix-'
                        ),  # label pages as 'Prefix-42', 'Prefix-43', ...
                    ]
                )
            )
        )
        yield pdf


def test_numbertree_crud(pagelabels_pdf):
    pdf = pagelabels_pdf
    # __init__
    nt = NumberTree(pdf.Root.PageLabels)
    assert nt.obj == pdf.Root.PageLabels

    # __contains__
    assert 0 in nt
    assert 'foo' not in nt
    assert 2 in nt

    # __getitem__
    assert isinstance(nt[0], Dictionary)
    with pytest.raises(IndexError):
        _ = nt[999]

    # __delitem__
    del nt[2]
    assert 2 not in nt

    # __setitem__
    message = "Life, universe, everything"
    nt[42] = Dictionary(Entry=message)
    assert 42 in nt
    assert nt[42].Entry == message
    nt[666] = 'beast'
    assert nt[666] == 'beast'


def test_numbertree_iter(pagelabels_pdf):
    pdf = pagelabels_pdf
    count = 0
    nt = NumberTree(pdf.Root.PageLabels)
    for name in nt:
        count += 1
        assert name in nt
    assert count == len(nt)

    assert 2 in nt.keys()
    assert len(nt.keys()) == len(nt.values()) == len(nt.items())
    assert nt == NumberTree(pdf.Root.PageLabels)


def test_numbertree_without_pdf():
    d = Dictionary()
    with pytest.raises(ValueError, match="owned"):
        _nt = NumberTree(d)


def test_numbertree_relabeling(pagelabels_pdf):
    pdf = pagelabels_pdf
    nt = NumberTree(pdf.Root.PageLabels)

    assert pdf.pages[1].label == 'ii'
    nt[0] = Dictionary(S=Name.R)
    assert pdf.pages[1].label == 'II'


def test_numbertree_contains_other_types(pagelabels_pdf):
    nt = NumberTree(pagelabels_pdf.Root.PageLabels)
    assert 0 in nt
    assert 'a' not in nt
    assert None not in nt
    assert 0.5 not in nt


def test_numbertree_iteration_is_a_snapshot(pagelabels_pdf):
    nt = NumberTree.new(pagelabels_pdf)
    for key in range(3):
        nt[key] = Dictionary()
    seen = []
    for key in nt:
        seen.append(key)
        nt[key + 10] = Dictionary()
    assert seen == [0, 1, 2]
    assert len(nt) == 6


def test_numbertree_set_python_values(pagelabels_pdf):
    nt = NumberTree.new(pagelabels_pdf)
    nt[2] = [1, 'two', Name.Three]
    nt[3] = {'/A': 1}
    assert nt[2] == Array([1, 'two', Name.Three])
    assert nt[3].A == 1
    with pytest.raises(ValueError, match='NaN'):
        nt[4] = float('nan')
    with pytest.raises(RuntimeError, match="don't know how to encode"):
        nt[5] = object()
    assert 4 not in nt
    assert 5 not in nt


def test_numbertree_missing_key_with_a_default(pagelabels_pdf):
    nt = NumberTree(pagelabels_pdf.Root.PageLabels)
    assert nt.get(4) is None
    assert nt.get(4, 'missing') == 'missing'
    assert nt.pop(4, None) is None
    assert 4 not in nt
    with pytest.raises(KeyError):
        nt.pop(4)
    marker = Name.X
    assert nt.setdefault(4, marker) == marker
    assert nt[4] == marker
    assert nt.setdefault(4, Name.Y) == marker


def test_numbertree_refuses_object_of_another_pdf(pagelabels_pdf):
    other = Pdf.new()
    foreign = other.make_indirect(Dictionary(A=1))
    nt = NumberTree.new(pagelabels_pdf)
    with pytest.raises(pikepdf.ForeignObjectError):
        nt[7] = foreign
    assert 7 not in nt
    nt[8] = pagelabels_pdf.copy_foreign(foreign)
    assert nt[8].A == 1
