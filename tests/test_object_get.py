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


@pytest.fixture(params=['in a Pdf', 'no owner'])
def page(request, pdf):
    if request.param == 'in a Pdf':
        page = pdf.add_blank_page()
    else:
        page = pikepdf.Page(Dictionary(Type=Name.Page))
    page.A = 1
    page.Items = Array([1, 2])
    return page


@pytest.mark.usefixtures('mode')
class TestPageGet:
    @pytest.mark.parametrize('key', ['/A', b'/A', Name.A, NamePath.A], ids=repr)
    def test_hit(self, page, key):
        assert page.get(key) == 1
        assert page.get(key, 'default') == 1

    @pytest.mark.parametrize(
        'key',
        ['/Missing', b'/Missing', Name.Missing, 'A', '', NamePath.Missing],
        ids=repr,
    )
    def test_miss(self, page, key):
        sentinel = object()
        assert page.get(key) is None
        assert page.get(key, sentinel) is sentinel
        assert page.get(key, default=sentinel) is sentinel

    # Unlike Object.get(), Page.get() returns the default only for a missing key
    @pytest.mark.parametrize(
        'key, error',
        [
            (0, TypeError),
            (None, TypeError),
            (NamePath.A.B, TypeError),
            (NamePath.Items[2], IndexError),
        ],
        ids=repr,
    )
    def test_wrong_kind_of_key(self, page, key, error):
        with pytest.raises(error):
            page.get(key, 'default')

    @pytest.mark.parametrize('key', ['/A', Name.A], ids=repr)
    def test_page_is_not_a_dictionary(self, key):
        with pytest.raises(ValueError, match='not a Dictionary or Stream'):
            pikepdf.Page(Array([1])).get(key, 'default')


def test_page_get_name_from_another_pdf(page):
    with pikepdf.new() as other:
        other.Root.Key = Name.A
        other.Root.MissingKey = Name.Missing
        with pikepdf.explicit_conversion():
            assert page.get(other.Root.Key) == 1
            assert page.get(other.Root.MissingKey, 'default') == 'default'


def test_page_get_shares_the_value(page):
    page.get(Name.Items).append(3)
    page.get('/Items').append(4)
    assert len(page.Items) == 4
