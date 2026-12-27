# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

from io import BytesIO

import pytest

import pikepdf
from pikepdf import Array, Dictionary, Name, Pdf, String
from pikepdf.models.actions import (
    Action,
    GoToAction,
    GoToDpAction,
    GoToEAction,
    GoToRAction,
    JavaScriptAction,
    LaunchAction,
    NamedAction,
    SetOCGStateAction,
    URIAction,
)


@pytest.mark.parametrize(
    ('subtype', 'cls'),
    [
        (Name.GoTo, GoToAction),
        (Name.GoToR, GoToRAction),
        (Name.GoToE, GoToEAction),
        (Name.GoToDp, GoToDpAction),
        (Name.Launch, LaunchAction),
        (Name.URI, URIAction),
        (Name.Named, NamedAction),
        (Name.SetOCGState, SetOCGStateAction),
        (Name.JavaScript, JavaScriptAction),
    ],
)
def test_action_dispatch_by_subtype(subtype, cls):
    obj = Dictionary(S=subtype)
    action = Action.from_dictionary(obj)
    assert isinstance(action, cls)
    assert action.subtype == subtype


def test_action_dispatch_unknown_subtype_falls_back_to_base():
    obj = Dictionary(S=Name.Rendition)
    action = Action.from_dictionary(obj)
    assert type(action) is Action
    assert action.subtype == Name.Rendition


def test_action_dispatch_missing_subtype_falls_back_to_base():
    obj = Dictionary()
    action = Action.from_dictionary(obj)
    assert type(action) is Action
    assert action.subtype is None


def test_goto_action_destination_field(resources):
    with Pdf.open(resources / 'outlines.pdf') as pdf:
        page_ref = pdf.pages[0].obj
        obj = Dictionary(S=Name.GoTo, D=Array([page_ref, Name.Fit]))
        action = Action.from_dictionary(obj)
        assert isinstance(action, GoToAction)
        assert action.destination == [page_ref, Name.Fit]

        action.destination = Array([page_ref, Name.FitH, 100])
        assert obj.D == [page_ref, Name.FitH, 100]

        action.destination = None
        assert Name.D not in obj


def test_goto_action_structure_destination():
    obj = Dictionary(S=Name.GoTo)
    action = GoToAction(obj)
    assert action.structure_destination is None
    action.structure_destination = Array([1, 2])
    assert obj.SD == [1, 2]
    action.structure_destination = None
    assert Name.SD not in obj


def test_goto_action_resolve_destination(resources):
    with Pdf.open(resources / 'outlines.pdf') as pdf:
        page_ref = pdf.pages[0].obj
        obj = Dictionary(S=Name.GoTo, D=Array([page_ref, Name.Fit]))
        action = Action.from_dictionary(obj)
        dest = action.resolve_destination(pdf)
        assert dest.page == page_ref


def test_goto_action_resolve_destination_none_when_unset():
    obj = Dictionary(S=Name.GoTo)
    action = GoToAction(obj)
    pdf = Pdf.new()
    pdf.add_blank_page()
    assert action.resolve_destination(pdf) is None


def test_gotor_action_fields():
    obj = Dictionary(
        S=Name.GoToR,
        F=String('other.pdf'),
        D=Array([0, Name.Fit]),
        NewWindow=True,
    )
    action = Action.from_dictionary(obj)
    assert isinstance(action, GoToRAction)
    assert action.destination == [0, Name.Fit]
    assert action.new_window is True
    with pikepdf.explicit_conversion():
        # Documented as bool, so it must stay a bool in explicit mode
        assert action.new_window is True
    action.new_window = False
    assert obj.NewWindow is False
    assert str(action.file_spec) == 'other.pdf'


def test_gotoe_action_fields():
    obj = Dictionary(S=Name.GoToE, D=Array([0, Name.Fit]))
    action = Action.from_dictionary(obj)
    assert isinstance(action, GoToEAction)
    assert action.destination == [0, Name.Fit]
    assert action.target is None
    action.target = Dictionary(R=Name.C)
    assert obj.T.R == Name.C


def test_gotodp_action_field():
    dp = Dictionary(Type=Name.DPart)
    obj = Dictionary(S=Name.GoToDp, Dp=dp)
    action = Action.from_dictionary(obj)
    assert isinstance(action, GoToDpAction)
    assert action.dpart == dp


def test_launch_action_fields():
    fs = Dictionary(Type=Name.Filespec, F=String('app.exe'))
    obj = Dictionary(S=Name.Launch, F=fs)
    action = Action.from_dictionary(obj)
    assert isinstance(action, LaunchAction)
    assert action.file_spec == fs
    assert action.new_window is None


def test_uri_action_fields():
    obj = Dictionary(S=Name.URI, URI=String('https://example.com'))
    action = Action.from_dictionary(obj)
    assert isinstance(action, URIAction)
    assert action.uri == 'https://example.com'
    assert action.is_map is False

    action.uri = 'https://example.org'
    assert str(obj.URI) == 'https://example.org'
    action.is_map = True
    assert obj.IsMap is True


@pytest.mark.parametrize(
    ('assigned', 'stored'),
    [
        pytest.param(
            'https://example.com/a b?q=%C3%B1#[x]%',
            b'https://example.com/a b?q=%C3%B1#[x]%',
            id='ascii-unchanged',
        ),
        pytest.param(
            'https://example.com/Ñandú?x=%20#ñ',
            b'https://example.com/%C3%91and%C3%BA?x=%20#%C3%B1',
            id='latin',
        ),
        pytest.param(
            'https://bücher.example/',
            b'https://b%C3%BCcher.example/',
            id='host',
        ),
        pytest.param(
            'https://example.com/漢😀',
            b'https://example.com/%E6%BC%A2%F0%9F%98%80',
            id='cjk-and-astral',
        ),
        pytest.param(
            'https://example.com/של',
            b'https://example.com/%D7%A9%D7%9C',
            id='right-to-left',
        ),
        pytest.param(
            'https://example.com/e\u0301',
            b'https://example.com/e%CC%81',
            id='combining-not-normalized',
        ),
        pytest.param(
            b'https://example.com/\xc3\x91',
            b'https://example.com/\xc3\x91',
            id='bytes-unchanged',
        ),
    ],
)
def test_uri_action_stored_bytes(assigned, stored):
    with Pdf.new() as pdf:
        page = pdf.add_blank_page()
        action = URIAction(Dictionary(S=Name.URI))
        action.uri = assigned
        page.Annots = Array(
            [Dictionary(Subtype=Name.Link, Rect=[0, 0, 9, 9], A=action.obj)]
        )
        bio = BytesIO()
        pdf.save(bio)

    with Pdf.open(bio) as reopened:
        action = URIAction(reopened.pages[0].Annots[0].A)
        assert bytes(action.obj.URI) == stored
        if isinstance(assigned, str):
            action.uri = action.uri
            assert bytes(action.obj.URI) == stored


@pytest.mark.parametrize(
    'conversion', [pikepdf.implicit_conversion, pikepdf.explicit_conversion]
)
def test_uri_action_reads_stored_bytes(conversion):
    with conversion():
        for raw in (
            b'https://example.com/\xc3\x91',  # UTF-8 without percent-encoding
            b'\xef\xbb\xbfhttps://example.com/\xc3\x91',  # UTF-8 with BOM
            b'https://example.com/\xd1',  # PDFDocEncoding
        ):
            action = URIAction(Dictionary(S=Name.URI, URI=String(raw)))
            assert action.uri == 'https://example.com/Ñ'
            action.uri = action.uri
            assert bytes(action.obj.URI) == b'https://example.com/%C3%91'
        assert URIAction(Dictionary(S=Name.URI, URI=5)).uri == '5'


@pytest.mark.parametrize('value', ['https://example.com/ñ\udcff', 5])
def test_uri_action_rejects_what_string_rejects(value):
    action = URIAction(Dictionary(S=Name.URI))
    with pytest.raises(TypeError):
        action.uri = value


def test_named_action_field():
    obj = Dictionary(S=Name.Named, N=Name.NextPage)
    action = Action.from_dictionary(obj)
    assert isinstance(action, NamedAction)
    assert action.name == Name.NextPage
    action.name = Name.PrevPage
    assert obj.N == Name.PrevPage


def test_setocgstate_action_fields():
    obj = Dictionary(S=Name.SetOCGState, State=Array([Name.ON]))
    action = Action.from_dictionary(obj)
    assert isinstance(action, SetOCGStateAction)
    assert action.state == [Name.ON]
    assert action.preserve_rb is True  # default per spec
    action.preserve_rb = False
    assert obj.PreserveRB is False


def test_javascript_action_field():
    obj = Dictionary(S=Name.JavaScript, JS=String('app.alert(1)'))
    action = Action.from_dictionary(obj)
    assert isinstance(action, JavaScriptAction)
    assert action.javascript == 'app.alert(1)'
    action.javascript = 'app.alert(2)'
    assert str(obj.JS) == 'app.alert(2)'


@pytest.mark.parametrize(
    'data',
    [
        b"app.alert('caf\xe9')",  # PDFDocEncoding
        b'\xfe\xff' + "app.alert('café')".encode('utf-16-be'),
        b'\xef\xbb\xbf' + "app.alert('café')".encode(),
    ],
    ids=['pdfdoc', 'utf16', 'utf8'],
)
def test_javascript_action_text_stream(data):
    with pikepdf.new() as pdf:
        obj = Dictionary(S=Name.JavaScript, JS=pdf.make_stream(data))
        action = Action.from_dictionary(obj)
        assert isinstance(action, JavaScriptAction)
        assert action.javascript == "app.alert('café')"


def test_javascript_action_missing_js():
    action = Action.from_dictionary(Dictionary(S=Name.JavaScript))
    assert isinstance(action, JavaScriptAction)
    assert action.javascript is None


def test_action_next_chain_single_dict():
    inner = Dictionary(S=Name.URI, URI=String('https://example.com'))
    obj = Dictionary(S=Name.GoTo, Next=inner)
    action = Action.from_dictionary(obj)
    nxt = action.next
    assert len(nxt) == 1
    assert isinstance(nxt[0], URIAction)


def test_action_next_chain_array():
    inner1 = Dictionary(S=Name.URI, URI=String('https://example.com'))
    inner2 = Dictionary(S=Name.Named, N=Name.NextPage)
    obj = Dictionary(S=Name.GoTo, Next=Array([inner1, inner2]))
    action = Action.from_dictionary(obj)
    nxt = action.next
    assert len(nxt) == 2
    assert isinstance(nxt[0], URIAction)
    assert isinstance(nxt[1], NamedAction)


def test_action_next_chain_empty_when_absent():
    obj = Dictionary(S=Name.GoTo)
    action = Action.from_dictionary(obj)
    assert action.next == []


def test_action_repr():
    obj = Dictionary(S=Name.GoTo)
    action = Action.from_dictionary(obj)
    assert 'GoToAction' in repr(action)
