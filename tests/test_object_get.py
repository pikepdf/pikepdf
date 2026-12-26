# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

"""What Object.get() and its relatives return when there is nothing to find."""

from __future__ import annotations

import pytest

import pikepdf
from pikepdf import Array, Dictionary, Name, NamePath, Stream, String

GETTERS = ['get', 'get_raw', 'get_int', 'get_dict']


@pytest.fixture(params=[pikepdf.implicit_conversion, pikepdf.explicit_conversion])
def mode(request):
    with request.param():
        yield


@pytest.fixture
def pdf():
    with pikepdf.new() as pdf:
        yield pdf


@pytest.fixture(params=['direct', 'indirect', 'stream'])
def holder(request, pdf):
    contents = Dictionary(A=1, Items=Array([1, 2]), Sub=Dictionary(B=2))
    if request.param == 'direct':
        return contents
    if request.param == 'indirect':
        return pdf.make_indirect(contents)
    return Stream(pdf, b'', contents)


@pytest.mark.usefixtures('mode')
@pytest.mark.parametrize('getter', GETTERS)
class TestMiss:
    @pytest.mark.parametrize(
        'key',
        [
            '/Missing',
            Name.Missing,
            'A',  # No leading slash
            '',
            NamePath.Missing,
            NamePath.Missing.B,
            NamePath.Sub.Missing,
            NamePath.A.B,  # An integer has no keys
            NamePath[0],  # A dictionary has no indexes
            NamePath.Items.B,
            NamePath.Items[2],
            NamePath.Items[-3],
        ],
        ids=repr,
    )
    def test_default(self, holder, getter, key):
        sentinel = object()
        assert getattr(holder, getter)(key) is None
        assert getattr(holder, getter)(key, sentinel) is sentinel

    @pytest.mark.parametrize('key', ['/A', Name.A, NamePath.A], ids=repr)
    @pytest.mark.parametrize(
        'make', [lambda: Array([1]), lambda: String('s'), lambda: Name.N]
    )
    def test_receiver_has_no_keys(self, getter, make, key):
        sentinel = object()
        assert getattr(make(), getter)(key, sentinel) is sentinel

    def test_null_value_is_absent(self, pdf, getter):
        for holder in (
            pikepdf.Object.parse(b'<< /N null >>'),
            pdf.make_indirect(pikepdf.Object.parse(b'<< /N null >>')),
        ):
            assert getattr(holder, getter)(Name.N, 'default') == 'default'
            assert getattr(holder, getter)(NamePath.N, 'default') == 'default'


def test_hit(holder):
    assert holder.get('/A') == holder.get(Name.A) == holder.get(NamePath.A) == 1
    assert holder.get(NamePath.Sub.B) == 2
    assert holder.get(NamePath.Items[-1]) == 2


def test_get_shares_the_value(holder):
    holder.get(Name.Sub).New = 1
    assert holder.Sub.New == 1
    holder.get(NamePath.Sub).New = 2
    assert holder.Sub.New == 2


def test_contains_path(holder):
    assert NamePath() in holder
    assert NamePath.Items[1] in holder
    for path in (
        NamePath.Missing,
        NamePath.A.B,
        NamePath[0],
        NamePath.Items[2],
        NamePath.Items.B,
    ):
        assert path not in holder


@pytest.mark.parametrize(
    'path, error, message',
    [
        (
            NamePath.Sub.Missing,
            KeyError,
            'Key /Missing not found; traversed NamePath.Sub',
        ),
        (
            NamePath.A.B,
            TypeError,
            'Expected Dictionary or Stream at NamePath.A, got integer',
        ),
        (NamePath[0], TypeError, 'Expected Array at NamePath, got '),
        (NamePath.Items[2], IndexError, 'Index 2 out of range at NamePath.Items'),
        (NamePath.Items[-3], IndexError, 'Index -1 out of range at NamePath.Items'),
    ],
    ids=repr,
)
def test_subscript_still_explains(holder, path, error, message):
    with pytest.raises(error) as excinfo:
        holder[path]
    assert message in str(excinfo.value)
