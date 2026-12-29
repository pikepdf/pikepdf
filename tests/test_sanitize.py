# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

from io import BytesIO

import pytest

import pikepdf
from pikepdf import (
    Array,
    AttachedFileSpec,
    Dictionary,
    Name,
    Pdf,
    String,
)
from pikepdf.sanitize import (
    Sanitizer,
    remove_attachments,
    remove_collection,
    remove_external_access,
    remove_javascript,
    remove_multimedia,
    remove_private_app_data,
    remove_search_index,
    remove_thumbnails,
    remove_web_capture,
)


def _js_action(pdf, code='app.alert(1)'):
    return pdf.make_indirect(Dictionary(S=Name.JavaScript, JS=String(code)))


@pytest.fixture
def pal(resources):
    with Pdf.open(resources / 'pal.pdf') as pdf:
        yield pdf


@pytest.fixture
def pdf_with_js(pal):
    """A PDF with JavaScript injected into every action-holder slot."""
    # Document-level named JavaScript.
    nt = pikepdf.NameTree.new(pal)
    nt['evil'] = _js_action(pal)
    pal.Root.Names = Dictionary(JavaScript=nt.obj)

    # Catalog OpenAction and additional actions.
    pal.Root.OpenAction = _js_action(pal)
    pal.Root.AA = Dictionary(WC=_js_action(pal))

    # Page additional actions.
    pal.pages[0].obj.AA = Dictionary(O=_js_action(pal))

    # Annotation /A and /AA.
    annot = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Widget,
            Rect=Array([0, 0, 10, 10]),
            A=_js_action(pal),
            AA=Dictionary(E=_js_action(pal)),
        )
    )
    pal.pages[0].obj.Annots = Array([annot])
    return pal


@pytest.fixture
def pdf_with_external(pal):
    """A PDF with each external-access action subtype, plus a /Next chain."""
    subtypes = [
        Dictionary(S=Name.URI, URI=String('http://example.com')),
        Dictionary(S=Name.Launch, F=String('calc.exe')),
        Dictionary(S=Name.GoToR, F=String('other.pdf')),
        Dictionary(S=Name.SubmitForm, F=String('http://example.com/submit')),
        Dictionary(S=Name.ImportData, F=String('data.fdf')),
    ]
    annots = []
    for action in subtypes:
        annots.append(
            pal.make_indirect(
                Dictionary(
                    Type=Name.Annot,
                    Subtype=Name.Link,
                    Rect=Array([0, 0, 10, 10]),
                    A=pal.make_indirect(action),
                )
            )
        )
    pal.pages[0].obj.Annots = Array(annots)
    return pal


@pytest.fixture
def pdf_with_attachments(pal, resources):
    fs = AttachedFileSpec.from_filepath(pal, resources / 'rle.pdf')
    pal.attachments['rle.pdf'] = fs
    pal.Root.AF = Array([fs.obj])
    pal.pages[0].obj.AF = Array([fs.obj])
    annot = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.FileAttachment,
            Rect=Array([0, 0, 10, 10]),
            FS=fs.obj,
        )
    )
    pal.pages[0].obj.Annots = Array([annot])
    return pal


# --- remove_javascript ---------------------------------------------------


def test_removes_named_javascript(pdf_with_js):
    remove_javascript(pdf_with_js)
    assert Name.JavaScript not in pdf_with_js.Root.Names


def test_removes_openaction_js(pdf_with_js):
    remove_javascript(pdf_with_js)
    assert Name.OpenAction not in pdf_with_js.Root


def test_removes_catalog_aa_js(pdf_with_js):
    remove_javascript(pdf_with_js)
    assert Name.AA not in pdf_with_js.Root


def test_removes_page_aa_js(pdf_with_js):
    remove_javascript(pdf_with_js)
    assert Name.AA not in pdf_with_js.pages[0].obj


def test_removes_annotation_a_and_aa_js(pdf_with_js):
    remove_javascript(pdf_with_js)
    annot = pdf_with_js.pages[0].obj.Annots[0]
    assert Name.A not in annot
    assert Name.AA not in annot


def test_preserves_nonjs_openaction(pal):
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    )
    remove_javascript(pal)
    assert pal.Root.OpenAction.S == Name.GoTo


def test_preserves_destination_array_openaction(pal):
    pal.Root.OpenAction = Array([pal.pages[0].obj, Name.Fit])
    remove_javascript(pal)
    assert isinstance(pal.Root.OpenAction, Array)


def test_javascript_idempotent(pdf_with_js):
    remove_javascript(pdf_with_js)
    remove_javascript(pdf_with_js)  # must not raise
    assert Name.JavaScript not in pdf_with_js.Root.Names


def test_javascript_noop_on_clean_pdf(pal):
    remove_javascript(pal)  # no Names, no actions: must not raise
    assert Name.OpenAction not in pal.Root


def test_javascript_visible_content_intact(pdf_with_js):
    before_pages = len(pdf_with_js.pages)
    before_box = list(pdf_with_js.pages[0].obj.MediaBox)
    remove_javascript(pdf_with_js)
    assert len(pdf_with_js.pages) == before_pages
    assert list(pdf_with_js.pages[0].obj.MediaBox) == before_box
    # Annotation is retained, only its scripts removed.
    assert len(pdf_with_js.pages[0].obj.Annots) == 1


def _rendition_js(pdf, **extra):
    return pdf.make_indirect(
        Dictionary(S=Name.Rendition, JS=String('app.alert(1)'), **extra)
    )


def _screen_annot(pdf, **slots):
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Annot, Subtype=Name.Screen, Rect=Array([0, 0, 10, 10]), **slots
        )
    )


def test_removes_rendition_js_openaction(pal):
    pal.Root.OpenAction = _rendition_js(pal)
    remove_javascript(pal)
    assert Name.OpenAction not in pal.Root


def test_removes_rendition_js_screen_annotation(pal):
    annot = _screen_annot(
        pal, A=_rendition_js(pal), AA=Dictionary(PO=_rendition_js(pal))
    )
    pal.pages[0].obj.Annots = Array([annot])
    pal.pages[0].obj.AA = Dictionary(O=_rendition_js(pal))
    remove_javascript(pal)
    assert Name.A not in annot
    assert Name.AA not in annot
    assert Name.AA not in pal.pages[0].obj


def test_removes_rendition_js_in_next_chain(pal):
    goto = Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(
            S=Name.GoTo,
            D=Array([pal.pages[0].obj, Name.Fit]),
            Next=Dictionary(S=Name.Rendition, JS=String('app.alert(1)'), Next=goto),
        )
    )
    remove_javascript(pal)
    assert pal.Root.OpenAction.Next.S == Name.GoTo
    assert Name.Next not in pal.Root.OpenAction.Next


def test_rendition_with_operation_keeps_media_loses_script(pal):
    rendition = pal.make_indirect(Dictionary(Type=Name.Rendition, S=Name.MR))
    annot = _screen_annot(pal)
    annot.A = _rendition_js(pal, OP=0, R=rendition, AN=annot)
    pal.pages[0].obj.Annots = Array([annot])
    remove_javascript(pal)
    assert annot.A.S == Name.Rendition
    assert annot.A.OP == 0
    assert Name.R in annot.A
    assert Name.JS not in annot.A


def test_sanitizer_removes_rendition_js(pal):
    pal.Root.OpenAction = _rendition_js(pal)
    Sanitizer().remove_javascript().apply(pal)
    assert Name.OpenAction not in pal.Root


def test_removes_rendition_js_shared_by_two_slots(pal):
    # The first slot strips the shared action; the second must not keep the rest.
    shared = _rendition_js(pal)
    pal.Root.OpenAction = shared
    pal.pages[0].obj.AA = Dictionary(O=shared)
    remove_javascript(pal)
    assert Name.OpenAction not in pal.Root
    assert Name.AA not in pal.pages[0].obj


def test_external_access_leaves_rendition_js(pal):
    # Only remove_javascript() targets scripts; other removals leave them alone.
    pal.Root.OpenAction = _rendition_js(pal)
    remove_external_access(pal)
    assert Name.JS in pal.Root.OpenAction


def _nav_nodes(pdf, first, second):
    """Install two linked navigation nodes on page 1; return them."""
    node1 = pdf.make_indirect(Dictionary(Type=Name.NavNode, **first))
    node2 = pdf.make_indirect(Dictionary(Type=Name.NavNode, Prev=node1, **second))
    node1.Next = node2
    pdf.pages[0].obj.PresSteps = node1
    return node1, node2


def test_removes_js_from_navigation_nodes(pal):
    node1, node2 = _nav_nodes(
        pal,
        dict(NA=_js_action(pal), PA=_js_action(pal)),
        dict(NA=_rendition_js(pal), PA=_js_action(pal)),
    )
    remove_javascript(pal)
    for node in (node1, node2):
        assert Name.NA not in node
        assert Name.PA not in node
    assert pal.pages[0].obj.PresSteps.Next.is_same_object_as(node2)


def test_navigation_nodes_preserve_benign_action(pal):
    goto = Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    uri = Dictionary(S=Name.URI, URI=String('http://example.com'))
    node1, node2 = _nav_nodes(pal, dict(NA=goto), dict(NA=uri))
    remove_javascript(pal)
    assert node1.NA.S == Name.GoTo
    assert node2.NA.S == Name.URI
    remove_external_access(pal)
    assert node1.NA.S == Name.GoTo
    assert Name.NA not in node2


def test_removes_multimedia_from_navigation_nodes(pal):
    node1, node2 = _nav_nodes(
        pal,
        dict(NA=Dictionary(S=Name.Rendition, OP=1)),
        dict(PA=Dictionary(S=Name.Sound)),
    )
    remove_multimedia(pal)
    assert Name.NA not in node1
    assert Name.PA not in node2


def test_navigation_nodes_cyclic_guard(pal):
    node1, node2 = _nav_nodes(pal, dict(NA=_js_action(pal)), dict(PA=_js_action(pal)))
    node2.Next = node1
    remove_javascript(pal)  # must terminate
    assert Name.NA not in node1
    assert Name.PA not in node2


def test_malformed_navigation_nodes_tolerated(pal):
    pal.pages[0].obj.PresSteps = 42
    remove_javascript(pal)  # must not raise
    pal.pages[0].obj.PresSteps = Dictionary(NA=42, Next=Name.Junk)
    remove_javascript(pal)  # must not raise


def test_rendition_js_roundtrip(pal, outpdf):
    pal.Root.OpenAction = _rendition_js(pal)
    remove_javascript(pal)
    pal.save(outpdf)
    with Pdf.open(outpdf) as out:
        assert Name.OpenAction not in out.Root


# The pdf_with_js fixture injects a bare /Widget annotation with no /AcroForm,
# so saving it legitimately raises PageCopyWarning about the orphaned widget.
@pytest.mark.filterwarnings("ignore::pikepdf.PageCopyWarning")
def test_javascript_roundtrip(pdf_with_js, outpdf):
    remove_javascript(pdf_with_js)
    pdf_with_js.save(outpdf)
    with Pdf.open(outpdf) as out:
        assert Name.JavaScript not in out.Root.get(Name.Names, Dictionary())
        assert Name.OpenAction not in out.Root


@pytest.mark.parametrize('subtype', [Name.JavaScript, Name.Rendition])
@pytest.mark.parametrize('linearize', [False, True])
def test_script_stream_dropped_on_save(pal, outpdf, subtype, linearize):
    """A script held in a stream must not linger as an unreferenced object."""

    def script_streams(pdf):
        return [
            obj
            for obj in pdf.objects
            if isinstance(obj, pikepdf.Stream) and b'app.alert' in obj.read_bytes()
        ]

    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(S=subtype, JS=pal.make_stream(b'app.alert(1)'))
    )
    buf = BytesIO()
    pal.save(buf)
    with Pdf.open(buf) as pdf:
        assert len(script_streams(pdf)) == 1
        remove_javascript(pdf)
        assert Name.OpenAction not in pdf.Root
        pdf.save(outpdf, linearize=linearize)
    with Pdf.open(outpdf) as out:
        assert script_streams(out) == []


def test_javascript_keeps_attached_script(pal):
    pal.attachments['script.js'] = AttachedFileSpec(pal, b'app.alert(1)')
    remove_javascript(pal)
    assert 'script.js' in pal.attachments
    remove_attachments(pal)
    assert 'script.js' not in pal.attachments


# --- remove_external_access ----------------------------------------------


@pytest.mark.parametrize('index', range(5))
def test_removes_each_external_subtype(pdf_with_external, index):
    remove_external_access(pdf_with_external)
    annot = pdf_with_external.pages[0].obj.Annots[index]
    assert Name.A not in annot


def test_link_annotation_retained_action_removed(pdf_with_external):
    remove_external_access(pdf_with_external)
    annots = pdf_with_external.pages[0].obj.Annots
    assert len(annots) == 5
    for annot in annots:
        assert annot.Subtype == Name.Link
        assert Name.Rect in annot
        assert Name.A not in annot


def test_splices_next_chain_array(pal):
    benign = Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    action = pal.make_indirect(
        Dictionary(
            S=Name.GoTo,
            D=Array([pal.pages[0].obj, Name.Fit]),
            Next=Array(
                [
                    Dictionary(S=Name.URI, URI=String('http://evil')),
                    benign,
                    Dictionary(S=Name.Launch, F=String('x')),
                ]
            ),
        )
    )
    annot = pal.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Link, A=action))
    pal.pages[0].obj.Annots = Array([annot])

    remove_external_access(pal)

    surviving = annot.A.Next
    # Only the benign GoTo survives; it is the single remaining /Next node.
    assert surviving.S == Name.GoTo


def test_splices_next_chain_single(pal):
    survivor = Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    action = pal.make_indirect(
        Dictionary(
            S=Name.GoTo,
            D=Array([pal.pages[0].obj, Name.Fit]),
            Next=Dictionary(
                S=Name.URI,
                URI=String('http://evil'),
                Next=survivor,
            ),
        )
    )
    annot = pal.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Link, A=action))
    pal.pages[0].obj.Annots = Array([annot])

    remove_external_access(pal)

    # The URI node is spliced out and its survivor grafted up.
    assert annot.A.Next.S == Name.GoTo


def test_cyclic_next_guard(pal):
    a = pal.make_indirect(Dictionary(S=Name.GoTo))
    b = pal.make_indirect(Dictionary(S=Name.URI, URI=String('http://evil')))
    a.Next = b
    b.Next = a  # cycle
    annot = pal.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Link, A=a))
    pal.pages[0].obj.Annots = Array([annot])

    remove_external_access(pal)  # must terminate, not hang or overflow


def test_deep_next_chain_fails_closed(pal):
    # A JavaScript action buried past the /Next recursion cap must not survive:
    # a pathological inline chain that is too deep to examine is severed, not
    # left in place (and not grafted upward).
    node = Dictionary(S=Name.JavaScript, JS=String("app.alert('pwn')"))
    for _ in range(80):
        node = Dictionary(S=Name.GoTo, Next=node)
    top = Dictionary(S=Name.Named, N=Name.NextPage, Next=node)
    annot = pal.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Link, A=top))
    pal.pages[0].obj.Annots = Array([annot])

    remove_javascript(pal)

    def has_js(action):
        while isinstance(action, Dictionary):
            if action.get(Name.S) == Name.JavaScript:
                return True
            nxt = action.get(Name.Next)
            if isinstance(nxt, Array):
                return any(has_js(child) for child in nxt)
            action = nxt
        return False

    assert not has_js(annot.A)


def _link_with_next(pdf, next_value):
    action = Dictionary(S=Name.GoTo, D=Array([pdf.pages[0].obj, Name.Fit]))
    action.Next = next_value
    annot = pdf.make_indirect(Dictionary(Type=Name.Annot, Subtype=Name.Link, A=action))
    pdf.pages[0].obj.Annots = Array([annot])
    return annot


def test_next_nested_array_fails_closed(pal):
    # /Next must hold an action or an array of actions. A nested array cannot
    # be examined as an action, so it is dropped rather than passed through.
    js = Dictionary(S=Name.JavaScript, JS=String('app.alert(1)'))
    annot = _link_with_next(pal, Array([Array([js])]))
    remove_javascript(pal)
    assert Name.Next not in annot.A


def test_next_nested_array_dropped_beside_benign_action(pal):
    benign = Dictionary(S=Name.Named, N=Name.NextPage)
    js = Dictionary(S=Name.JavaScript, JS=String('app.alert(1)'))
    annot = _link_with_next(pal, Array([benign, Array([js])]))
    remove_javascript(pal)
    assert annot.A.Next.S == Name.Named


@pytest.mark.parametrize(
    'junk',
    [
        pytest.param(lambda pdf: 42, id='integer'),
        pytest.param(lambda pdf: Array([42]), id='array-of-integer'),
        pytest.param(lambda pdf: Array([True, 1.5, None]), id='array-of-scalars'),
        pytest.param(lambda pdf: Name.Foo, id='name'),
        pytest.param(lambda pdf: String('x'), id='string'),
        pytest.param(lambda pdf: Dictionary(Foo=1), id='non-action-dict'),
        pytest.param(lambda pdf: pdf.make_indirect(7), id='indirect-integer'),
    ],
)
def test_next_non_action_members_dropped(pal, junk):
    annot = _link_with_next(pal, junk(pal))
    remove_javascript(pal)
    assert Name.Next not in annot.A


def test_hoists_successor_of_a_removed_slot_action(pal):
    # The action filling the slot is removed, but what it chained to is not
    # targeted and must survive, as it does one level further down the chain.
    goto = pal.make_indirect(
        Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    )
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(S=Name.JavaScript, JS=String('app.alert(1)'), Next=goto)
    )

    remove_javascript(pal)

    assert pal.Root.OpenAction.S == Name.GoTo
    assert Name.Next not in pal.Root.OpenAction


def test_hoists_successor_of_a_removed_annotation_action(pal):
    goto = pal.make_indirect(
        Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    )
    annot = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([0, 0, 10, 10]),
            A=pal.make_indirect(
                Dictionary(S=Name.URI, URI=String('http://example.com'), Next=goto)
            ),
        )
    )
    pal.pages[0].obj.Annots = Array([annot])

    remove_external_access(pal)

    assert annot.A.S == Name.GoTo


def test_hoists_first_successor_and_chains_the_remaining_ones(pal):
    # A slot holds one action, so the siblings move onto the first survivor's
    # own /Next, keeping the order a viewer would have performed them in.
    first = pal.make_indirect(Dictionary(S=Name.Named, N=Name.NextPage))
    first.Next = pal.make_indirect(
        Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    )
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(
            S=Name.JavaScript,
            JS=String('app.alert(1)'),
            Next=Array(
                [first, pal.make_indirect(Dictionary(S=Name.Named, N=Name.PrevPage))]
            ),
        )
    )

    remove_javascript(pal)

    hoisted = pal.Root.OpenAction
    assert hoisted.N == Name.NextPage
    assert [child.S for child in hoisted.Next] == [Name.GoTo, Name.Named]


def test_hoisted_successor_is_cleaned_before_it_takes_the_slot(pal):
    # A targeted action hiding behind the survivor must not ride up with it.
    buried = pal.make_indirect(
        Dictionary(S=Name.GoTo, D=Array([pal.pages[0].obj, Name.Fit]))
    )
    buried.Next = _js_action(pal)
    survivor = pal.make_indirect(Dictionary(S=Name.Named, N=Name.NextPage, Next=buried))
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(S=Name.JavaScript, JS=String('app.alert(1)'), Next=survivor)
    )

    remove_javascript(pal)

    assert pal.Root.OpenAction.N == Name.NextPage
    assert pal.Root.OpenAction.Next.S == Name.GoTo
    assert Name.Next not in pal.Root.OpenAction.Next


def test_slot_removed_when_every_successor_is_targeted(pal):
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(
            S=Name.JavaScript,
            JS=String('app.alert(1)'),
            Next=Array([_js_action(pal), _js_action(pal, 'app.alert(2)')]),
        )
    )

    remove_javascript(pal)

    assert Name.OpenAction not in pal.Root


def test_slot_removed_when_a_removed_action_has_a_junk_successor(pal):
    # /Next holding a nested array cannot be examined, so there is nothing
    # left to hoist and the slot goes.
    pal.Root.OpenAction = pal.make_indirect(
        Dictionary(
            S=Name.JavaScript,
            JS=String('app.alert(1)'),
            Next=Array([Array([_js_action(pal)])]),
        )
    )

    remove_javascript(pal)

    assert Name.OpenAction not in pal.Root


def test_self_referential_removed_action_leaves_nothing_behind(pal):
    action = _js_action(pal)
    action.Next = action  # cycle through the slot's own action

    pal.Root.OpenAction = action
    remove_javascript(pal)

    assert Name.OpenAction not in pal.Root


def test_hoisting_an_additional_action_keeps_the_aa_dictionary(pal):
    opened = _js_action(pal)
    opened.Next = pal.make_indirect(Dictionary(S=Name.Named, N=Name.NextPage))
    pal.pages[0].obj.AA = Dictionary(O=opened, C=_js_action(pal, 'app.alert(2)'))

    remove_javascript(pal)

    aa = pal.pages[0].obj.AA
    assert aa.O.N == Name.NextPage
    assert Name.C not in aa


def _named(pdf, name, **extra):
    return pdf.make_indirect(Dictionary(S=Name.Named, N=Name('/' + name), **extra))


def _links(pdf, *actions):
    """Install one link annotation on page 1 per action; return them."""
    annots = [
        pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Link, Rect=Array([0, 0, 9, 9]), A=action
            )
        )
        for action in actions
    ]
    pdf.pages[0].obj.Annots = Array(annots)
    return annots


@pytest.mark.parametrize('extra', [{}, {'OP': 1}])
def test_hoisted_rendition_loses_its_script(pal, extra):
    # A script must not survive by moving into the slot of the one before it.
    pal.Root.OpenAction = Dictionary(
        S=Name.JavaScript,
        JS=String('app.alert(1)'),
        Next=Dictionary(S=Name.Rendition, JS=String('app.alert(2)'), **extra),
    )
    remove_javascript(pal)
    if extra:
        assert pal.Root.OpenAction.S == Name.Rendition
        assert Name.JS not in pal.Root.OpenAction
    else:
        assert Name.OpenAction not in pal.Root


def test_hoisting_from_navigation_node(pal):
    action = _js_action(pal)
    action.Next = Array(
        [Dictionary(S=Name.Trans), Dictionary(S=Name.Rendition, JS=String('x'))]
    )
    pal.pages[0].obj.PresSteps = Dictionary(NA=action)
    remove_javascript(pal)
    assert pal.pages[0].obj.PresSteps.NA.S == Name.Trans
    assert Name.Next not in pal.pages[0].obj.PresSteps.NA


def test_hoisting_does_not_change_shared_survivor(pal):
    # The first survivor is also the action of an unrelated link.
    a, b, c = (_named(pal, n) for n in 'ABC')
    js1, js2 = _js_action(pal), _js_action(pal)
    js1.Next = Array([a, b])
    js2.Next = Array([a, c])
    link1, link2, link3 = _links(pal, a, js1, js2)

    remove_javascript(pal)

    assert link1.A.N == Name.A
    assert Name.Next not in link1.A
    assert (link2.A.N, link2.A.Next.N) == (Name.A, Name.B)
    assert (link3.A.N, link3.A.Next.N) == (Name.A, Name.C)


@pytest.mark.parametrize('js_first', [False, True])
def test_repeated_benign_action_stays_in_shared_survivor(pal, js_first):
    b = _named(pal, 'B')
    a = _named(pal, 'A', Next=b)
    js = _js_action(pal)
    js.Next = Array([b, a])
    links = _links(pal, *((js, a) if js_first else (a, js)))

    remove_javascript(pal)

    script_link, plain_link = links if js_first else reversed(links)
    assert plain_link.A.Next.N == Name.B
    assert script_link.A.N == Name.B
    assert script_link.A.Next.N == Name.A
    assert script_link.A.Next.Next.N == Name.B


def test_shared_next_chain_is_not_walked_repeatedly(pal):
    # Each level names the next one twice, so there are 2**40 paths.
    node = _js_action(pal)
    for _ in range(40):
        node = pal.make_indirect(Dictionary(S=Name.GoTo, Next=Array([node, node])))
    pal.Root.OpenAction = node
    remove_javascript(pal)  # must finish promptly
    for _ in range(39):
        node = node.Next[0]
    assert Name.Next not in node


@pytest.mark.parametrize('event', ['K', 'F', 'V', 'C'])
def test_field_script_event_is_not_given_another_action(pal, event):
    # ISO 32000-2 Table 199: these events hold ECMAScript actions only.
    js = _js_action(pal)
    js.Next = _named(pal, 'NextPage')
    field = pal.make_indirect(Dictionary(T=String('f'), AA=Dictionary()))
    field.AA[Name('/' + event)] = js
    pal.Root.AcroForm = Dictionary(Fields=Array([field]))
    remove_javascript(pal)
    assert Name.AA not in field


@pytest.mark.parametrize('event', ['WC', 'WS', 'DS', 'WP', 'DP'])
def test_catalog_script_event_is_not_given_another_action(pal, event):
    # ISO 32000-2 Table 200: these events hold ECMAScript actions only.
    js = _js_action(pal)
    js.Next = _named(pal, 'NextPage')
    pal.Root.AA = Dictionary()
    pal.Root.AA[Name('/' + event)] = js
    remove_javascript(pal)
    assert Name.AA not in pal.Root


def test_page_close_event_keeps_benign_successor(pal):
    # /C is a script event on a form field, but any action on a page.
    js = _js_action(pal)
    js.Next = _named(pal, 'NextPage')
    pal.pages[0].obj.AA = Dictionary(C=js)
    remove_javascript(pal)
    assert pal.pages[0].obj.AA.C.S == Name.Named


def _install_named_page(pdf, tree, page, *, nested=False):
    """Put *page* in the /Templates or /Pages name tree, not the page tree."""
    leaf = pdf.make_indirect(Dictionary(Names=Array([String('t'), page])))
    if nested:
        leaf.Limits = Array([String('t'), String('t')])
        leaf = pdf.make_indirect(Dictionary(Kids=Array([leaf])))
    pdf.Root.Names = Dictionary({'/' + tree: leaf})
    return page


@pytest.mark.parametrize('nested', [False, True])
@pytest.mark.parametrize('tree', ['Templates', 'Pages'])
def test_removes_js_from_named_page(pal, tree, nested):
    # ISO 32000-2 12.7.7: a template page is not in the page tree.
    annot = pal.make_indirect(
        Dictionary(
            Subtype=Name.Widget, A=_js_action(pal), AA=Dictionary(E=_js_action(pal))
        )
    )
    page = _install_named_page(
        pal,
        tree,
        pal.make_indirect(
            Dictionary(
                Type=Name.Template,
                AA=Dictionary(O=_js_action(pal)),
                PresSteps=Dictionary(NA=_js_action(pal)),
                Annots=Array([annot]),
            )
        ),
        nested=nested,
    )
    remove_javascript(pal)
    assert Name.AA not in page
    assert Name.NA not in page.PresSteps
    assert Name.A not in annot
    assert Name.AA not in annot


def test_named_page_in_cyclic_name_tree(pal):
    page = pal.make_indirect(
        Dictionary(Type=Name.Template, AA=Dictionary(O=_js_action(pal)))
    )
    node = pal.make_indirect(Dictionary(Names=Array([String('t'), page])))
    node.Kids = Array([node])
    pal.Root.Names = Dictionary(Templates=node)
    remove_javascript(pal)  # must terminate
    assert Name.AA not in page


def test_other_removals_cover_template_pages(pal):
    link = pal.make_indirect(
        Dictionary(Subtype=Name.Link, A=Dictionary(S=Name.URI, URI=String('http://x')))
    )
    attached = pal.make_indirect(
        Dictionary(Subtype=Name.FileAttachment, FS=Dictionary(F=String('x')))
    )
    movie = pal.make_indirect(Dictionary(Subtype=Name.Movie, Movie=Dictionary()))
    page = _install_named_page(
        pal,
        'Templates',
        pal.make_indirect(
            Dictionary(
                Type=Name.Template,
                Annots=Array([link, attached, movie]),
                Thumb=pal.make_stream(b''),
                PieceInfo=Dictionary(),
            )
        ),
    )
    remove_external_access(pal)
    remove_attachments(pal)
    remove_multimedia(pal)
    remove_thumbnails(pal)
    remove_private_app_data(pal)
    assert Name.A not in link
    assert Name.FS not in attached
    assert Name.Movie not in movie
    assert Name.Thumb not in page
    assert Name.PieceInfo not in page
    assert len(page.Annots) == 3


def test_removes_gotoe_embedded_action(pal):
    annot = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Link,
            Rect=Array([0, 0, 10, 10]),
            A=pal.make_indirect(Dictionary(S=Name.GoToE, F=String('embedded.pdf'))),
        )
    )
    pal.pages[0].obj.Annots = Array([annot])
    remove_external_access(pal)
    assert Name.A not in annot


def test_external_idempotent(pdf_with_external):
    remove_external_access(pdf_with_external)
    remove_external_access(pdf_with_external)
    for annot in pdf_with_external.pages[0].obj.Annots:
        assert Name.A not in annot


def test_external_noop_on_clean_pdf(pal):
    remove_external_access(pal)


# --- outline (bookmark) actions ------------------------------------------


def _outline_item(pdf, action, title='item'):
    return pdf.make_indirect(Dictionary(Title=String(title), A=action))


def _install_outline(pdf, *items):
    outlines = pdf.make_indirect(
        Dictionary(Type=Name.Outlines, First=items[0], Last=items[-1], Count=len(items))
    )
    for i, item in enumerate(items):
        item.Parent = outlines
        if i > 0:
            item.Prev = items[i - 1]
        if i < len(items) - 1:
            item.Next = items[i + 1]
    pdf.Root.Outlines = outlines
    return outlines


def test_removes_javascript_from_outline_item(pal):
    item = _outline_item(pal, _js_action(pal))
    _install_outline(pal, item)
    remove_javascript(pal)
    assert Name.A not in item


def test_removes_external_access_from_outline_item(pal):
    item = _outline_item(pal, Dictionary(S=Name.URI, URI=String('http://evil')))
    _install_outline(pal, item)
    remove_external_access(pal)
    assert Name.A not in item


def test_outline_traverses_siblings_and_children(pal):
    sibling = _outline_item(pal, _js_action(pal), 'sibling')
    child = _outline_item(pal, _js_action(pal), 'child')
    first = _outline_item(pal, _js_action(pal), 'first')
    _install_outline(pal, first, sibling)
    # Give the first item a child.
    first.First = child
    first.Last = child
    child.Parent = first
    remove_javascript(pal)
    assert Name.A not in first
    assert Name.A not in sibling
    assert Name.A not in child


def test_outline_preserves_dest_only_item(pal):
    item = pal.make_indirect(
        Dictionary(Title=String('x'), Dest=Array([pal.pages[0].obj, Name.Fit]))
    )
    _install_outline(pal, item)
    remove_javascript(pal)
    assert Name.Dest in item


def test_outline_cyclic_guard(pal):
    a = _outline_item(pal, _js_action(pal), 'a')
    b = _outline_item(pal, _js_action(pal), 'b')
    _install_outline(pal, a, b)
    b.Next = a  # cycle back
    remove_javascript(pal)  # must terminate
    assert Name.A not in a
    assert Name.A not in b


# --- form field actions --------------------------------------------------


def _field(pdf, name, action, **kwargs):
    return pdf.make_indirect(
        Dictionary(FT=Name.Tx, T=String(name), AA=Dictionary(K=action), **kwargs)
    )


def _widget(pdf, parent, **kwargs):
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Widget,
            Parent=parent,
            Rect=Array([0, 0, 100, 20]),
            **kwargs,
        )
    )


def test_removes_js_from_field_split_from_widget(pal):
    field = _field(pal, 'f', _js_action(pal))
    widget = _widget(pal, field)
    field.Kids = Array([widget])
    pal.Root.AcroForm = Dictionary(Fields=Array([field]))
    pal.pages[0].obj.Annots = Array([widget])
    remove_javascript(pal)
    assert Name.AA not in field


def test_removes_js_from_hidden_field(pal):
    hidden = _field(pal, 'h', _js_action(pal))
    pal.Root.AcroForm = Dictionary(Fields=Array([hidden]), CO=Array([hidden]))
    remove_javascript(pal)
    assert Name.AA not in hidden


def test_removes_js_from_nested_field_tree(pal):
    grandchild = _field(pal, 'gc', _js_action(pal))
    child = _field(pal, 'c', _js_action(pal), Kids=Array([grandchild]))
    parent = _field(pal, 'p', _js_action(pal), Kids=Array([child]))
    pal.Root.AcroForm = Dictionary(Fields=Array([parent]))
    remove_javascript(pal)
    for node in (parent, child, grandchild):
        assert Name.AA not in node


def test_removes_external_access_from_hidden_field(pal):
    submit = Dictionary(S=Name.SubmitForm, F=String('https://evil.example/'))
    kid = _field(pal, 'kid', submit)
    parent = pal.make_indirect(Dictionary(T=String('p'), Kids=Array([kid])))
    pal.Root.AcroForm = Dictionary(Fields=Array([parent]))
    remove_external_access(pal)
    assert Name.AA not in kid


def test_removes_action_from_widget_not_on_any_page(pal):
    field = _field(pal, 'f', _js_action(pal))
    widget = _widget(pal, field, A=_js_action(pal), AA=Dictionary(E=_js_action(pal)))
    field.Kids = Array([widget])
    pal.Root.AcroForm = Dictionary(Fields=Array([field]))
    remove_javascript(pal)
    assert Name.A not in widget
    assert Name.AA not in widget


def test_field_tree_cyclic_guard(pal):
    child = _field(pal, 'c', _js_action(pal))
    parent = _field(pal, 'p', _js_action(pal), Kids=Array([child]))
    child.Kids = Array([parent])  # cycle
    pal.Root.AcroForm = Dictionary(Fields=Array([parent, parent]))
    remove_javascript(pal)  # must terminate
    assert Name.AA not in parent
    assert Name.AA not in child


def test_field_preserves_non_targeted_action(pal):
    reset = Dictionary(S=Name.ResetForm)
    field = _field(pal, 'f', reset)
    pal.Root.AcroForm = Dictionary(Fields=Array([field]))
    remove_javascript(pal)
    assert field.AA.K.S == Name.ResetForm


def test_malformed_acroform_fields_tolerated(pal):
    pal.Root.AcroForm = Dictionary(Fields=Array([Name.Bogus, 42]))
    remove_javascript(pal)
    pal.Root.AcroForm = Dictionary(Fields=Name.Bogus)
    remove_javascript(pal)


# --- places a viewer looks that the specification does not define ---------


def _stream_dict(pdf, **entries):
    """A stream standing where a dictionary belongs."""
    stream = pdf.make_stream(b'')
    for key, value in entries.items():
        stream[Name('/' + key)] = value
    return stream


def _slot_unlisted_field(pdf, action):
    field = _field(pdf, 'f', action)
    pdf.pages[0].obj.Annots = Array([_widget(pdf, field)])
    pdf.Root.AcroForm = Dictionary(Fields=Array([]))


def _slot_unlisted_parent_of_listed_field(pdf, action):
    parent = _field(pdf, 'p', action)
    child = pdf.make_indirect(Dictionary(T=String('c'), Parent=parent))
    pdf.Root.AcroForm = Dictionary(Fields=Array([child]))


def _slot_aa_is_stream(pdf, action):
    widget = _widget(pdf, Dictionary(), AA=_stream_dict(pdf, K=action))
    pdf.pages[0].obj.Annots = Array([widget])


def _slot_annotation_is_stream(pdf, action):
    pdf.pages[0].obj.Annots = Array([_stream_dict(pdf, Subtype=Name.Link, A=action)])


def _slot_page_tree_node_aa(pdf, action):
    pdf.Root.Pages.AA = Dictionary(O=action)


def _slot_page_tree_node_annots(pdf, action):
    pdf.Root.Pages.Annots = Array([Dictionary(Subtype=Name.Link, A=action)])


def _slot_catalog_parent(pdf, action):
    pdf.Root.Parent = Dictionary(AA=Dictionary(WC=action))


def _slot_page_a(pdf, action):
    pdf.pages[0].obj.A = action


def _slot_array_in_a(pdf, action):
    pdf.pages[0].obj.Annots = Array(
        [Dictionary(Subtype=Name.Link, A=Array([Array([action])]))]
    )


def _slot_array_in_aa_event(pdf, action):
    pdf.pages[0].obj.AA = Dictionary(O=Array([action]))


def _slot_next_of_untyped_action(pdf, action):
    pdf.pages[0].obj.AA = Dictionary(O=Dictionary(Next=Dictionary(Next=action)))


def _slot_next_of_open_action(pdf, action):
    pdf.Root.OpenAction = Dictionary(Next=Array([action]))


def _slot_link_pa(pdf, action):
    pdf.pages[0].obj.Annots = Array([Dictionary(Subtype=Name.Link, PA=action)])


_UNUSUAL_SLOTS = [
    _slot_unlisted_field,
    _slot_unlisted_parent_of_listed_field,
    _slot_aa_is_stream,
    _slot_annotation_is_stream,
    _slot_page_tree_node_aa,
    _slot_page_tree_node_annots,
    _slot_catalog_parent,
    _slot_page_a,
    _slot_array_in_a,
    _slot_array_in_aa_event,
    _slot_next_of_untyped_action,
    _slot_next_of_open_action,
    _slot_link_pa,
]


@pytest.mark.parametrize('install', _UNUSUAL_SLOTS)
@pytest.mark.parametrize(
    'remove, entries',
    [
        (remove_javascript, dict(S=Name.JavaScript, JS='MARKER')),
        (remove_javascript, dict(S=Name.Rendition, JS='MARKER')),
        (remove_external_access, dict(S=Name.URI, URI='MARKER')),
        (remove_multimedia, dict(S=Name.Movie, T='MARKER')),
    ],
    ids=['javascript', 'rendition-js', 'uri', 'movie'],
)
def test_action_in_unusual_slot_removed(pal, install, remove, entries):
    def survives():
        bio = BytesIO()
        pal.save(
            bio,
            object_stream_mode=pikepdf.ObjectStreamMode.disable,
        )
        return b'MARKER' in bio.getvalue()

    install(pal, pal.make_indirect(Dictionary(**entries)))
    assert survives()
    remove(pal)
    assert not survives()


@pytest.mark.parametrize('install', _UNUSUAL_SLOTS)
def test_untargeted_action_in_unusual_slot_kept(pal, install):
    install(pal, pal.make_indirect(Dictionary(S=Name.GoTo, D=String('MARKER'))))
    before = BytesIO()
    pal.save(before, static_id=True)
    remove_javascript(pal)
    remove_external_access(pal)
    remove_multimedia(pal)
    after = BytesIO()
    pal.save(after, static_id=True)
    assert after.getvalue() == before.getvalue()


def test_structure_attributes_are_not_actions(pal):
    # /A of a structure element holds attributes, often in an array.
    layout = Dictionary(O=Name.Layout, Placement=Name.Block)
    elem = Dictionary(S=Name.P, A=Array([layout, 0]))
    pal.Root.StructTreeRoot = Dictionary(
        K=Array([elem, Dictionary(S=Name.P, A=layout)])
    )
    Sanitizer().remove_javascript().remove_external_access().remove_multimedia().apply(
        pal
    )
    kids = pal.Root.StructTreeRoot.K
    assert kids[0].A[0].O == Name.Layout
    assert kids[1].A.Placement == Name.Block


def test_names_as_stream(pal):
    tree = Dictionary(Names=Array([String('x'), _js_action(pal)]))
    pal.Root.Names = _stream_dict(pal, JavaScript=tree, Renditions=Dictionary())
    remove_javascript(pal)
    remove_multimedia(pal)
    assert Name.JavaScript not in pal.Root.Names
    assert Name.Renditions not in pal.Root.Names


def test_defangs_media_annotation_on_page_tree_node(pal):
    annot = Dictionary(Subtype=Name.Movie, Movie=Dictionary(F=String('m.avi')))
    pal.Root.Pages.Annots = Array([annot])
    remove_multimedia(pal)
    assert Name.Movie not in pal.Root.Pages.Annots[0]


def test_untyped_action_cycle_terminates(pal):
    action = pal.make_indirect(Dictionary())
    action.Next = Array([action])
    pal.pages[0].obj.AA = Dictionary(O=action)
    remove_javascript(pal)
    assert Name.O in pal.pages[0].obj.AA


# --- remove_attachments --------------------------------------------------


def test_clears_embedded_files(pdf_with_attachments):
    remove_attachments(pdf_with_attachments)
    assert len(pdf_with_attachments.attachments) == 0
    assert Name.EmbeddedFiles not in pdf_with_attachments.Root.get(
        Name.Names, Dictionary()
    )


def test_removes_af_catalog_and_page(pdf_with_attachments):
    remove_attachments(pdf_with_attachments)
    assert Name.AF not in pdf_with_attachments.Root
    assert Name.AF not in pdf_with_attachments.pages[0].obj


def test_defangs_file_attachment_annot(pdf_with_attachments):
    remove_attachments(pdf_with_attachments)
    annot = pdf_with_attachments.pages[0].obj.Annots[0]
    assert annot.Subtype == Name.FileAttachment  # annotation retained
    assert Name.FS not in annot


def test_removes_af_from_xobject(pdf_with_attachments):
    pdf = pdf_with_attachments
    fs = pdf.pages[0].obj.AF[0]  # reuse the existing file spec
    xobj = pdf.make_indirect(
        Dictionary(Type=Name.XObject, Subtype=Name.Form, AF=Array([fs]))
    )
    pdf.pages[0].obj.Resources = Dictionary(XObject=Dictionary(Fm0=xobj))
    remove_attachments(pdf)
    assert Name.AF not in xobj


def test_removes_af_from_structure_element(pdf_with_attachments):
    pdf = pdf_with_attachments
    fs = pdf.pages[0].obj.AF[0]
    elem = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.P, AF=Array([fs])))
    pdf.Root.StructTreeRoot = pdf.make_indirect(
        Dictionary(Type=Name.StructTreeRoot, K=elem)
    )
    remove_attachments(pdf)
    assert Name.AF not in elem


def test_preserves_unrelated_af_key(pal):
    # An /AF key whose value is not an embedded-file specification must be left
    # alone: it is not an associated-files reference.
    obj = pal.make_indirect(Dictionary(AF=String('innocent value')))
    pal.Root.SomeKey = obj
    remove_attachments(pal)
    assert Name.AF in obj


def test_preserves_external_associated_file_without_ef(pal):
    # An associated file that references an external file (no embedded /EF
    # payload) carries no embedded bytes, so it is preserved.
    spec = pal.make_indirect(Dictionary(Type=Name.Filespec, F=String('external.txt')))
    obj = pal.make_indirect(Dictionary(AF=Array([spec])))
    pal.Root.SomeKey = obj
    remove_attachments(pal)
    assert Name.AF in obj


def test_attachments_roundtrip(pdf_with_attachments, outpdf):
    remove_attachments(pdf_with_attachments)
    pdf_with_attachments.save(outpdf)
    with Pdf.open(outpdf) as out:
        assert not out.attachments._has_embedded_files


def test_attachments_idempotent(pdf_with_attachments):
    remove_attachments(pdf_with_attachments)
    remove_attachments(pdf_with_attachments)
    assert len(pdf_with_attachments.attachments) == 0


def test_attachments_noop_on_clean_pdf(pal):
    remove_attachments(pal)
    assert len(pal.attachments) == 0


PAYLOAD = b'payload that must not survive'


def _embedded_spec(pdf, **kwargs):
    """An indirect file specification that embeds PAYLOAD."""
    stream = pdf.make_stream(PAYLOAD, Type=Name.EmbeddedFile)
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Filespec, F=String('a.bin'), EF=Dictionary(F=stream), **kwargs
        )
    )


def _payload_survives(pdf):
    """Whether the payload is still in the file after saving it."""
    bio = BytesIO()
    pdf.save(bio)
    bio.seek(0)
    with Pdf.open(bio) as out:
        return any(
            isinstance(obj, pikepdf.Stream) and obj.read_bytes() == PAYLOAD
            for obj in out.objects
        )


def _af_direct_annotation(pdf, spec):
    pdf.pages[0].obj.Annots = Array(
        [Dictionary(Type=Name.Annot, Subtype=Name.Text, AF=Array([spec]))]
    )


def _af_direct_structure_element(pdf, spec):
    pdf.Root.StructTreeRoot = Dictionary(
        K=Array([Dictionary(S=Name.Sect, K=Dictionary(S=Name.P, AF=Array([spec])))])
    )


def _property_list(value, *, indirect=False):
    def install(pdf, spec):
        entry = value(spec)
        if indirect:
            entry = pdf.make_indirect(entry)
        pdf.pages[0].obj.Resources = Dictionary(Properties=Dictionary(MF1=entry))

    return install


def _af_related_files_only(pdf, spec):
    related = Array([String('b.bin'), spec.EF.F])
    pdf.Root.AF = Array(
        [Dictionary(Type=Name.Filespec, F=String('a'), RF=Dictionary(F=related))]
    )


def _file_attachment_behind_popup(pdf, spec):
    parent = pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.FileAttachment, FS=spec)
    )
    pdf.pages[0].obj.Annots = Array(
        [Dictionary(Type=Name.Annot, Subtype=Name.Popup, Parent=parent)]
    )


def _file_attachment_on_page_tree_node(pdf, spec):
    pdf.Root.Pages.Annots = Array(
        [Dictionary(Type=Name.Annot, Subtype=Name.FileAttachment, FS=spec)]
    )


def _names_dictionary_is_stream(pdf, spec):
    names = pdf.make_stream(b'')
    names.EmbeddedFiles = Dictionary(Names=Array([String('a.bin'), spec]))
    pdf.Root.Names = names


@pytest.mark.parametrize(
    'install',
    [
        pytest.param(_af_direct_annotation, id='direct-annotation'),
        pytest.param(_af_direct_structure_element, id='direct-structure-element'),
        pytest.param(
            _property_list(lambda spec: Dictionary(AF=Array([spec]))), id='property-af'
        ),
        pytest.param(
            _property_list(lambda spec: Dictionary(MCAF=Array([spec]))),
            id='property-mcaf',
        ),
        pytest.param(
            _property_list(lambda spec: Dictionary(MCAF=Array([spec])), indirect=True),
            id='property-mcaf-indirect',
        ),
        pytest.param(
            _property_list(lambda spec: Array([spec])), id='property-bare-array'
        ),
        pytest.param(_property_list(lambda spec: spec), id='property-bare-filespec'),
        pytest.param(_af_related_files_only, id='related-files-only'),
        pytest.param(_file_attachment_behind_popup, id='popup-parent'),
        pytest.param(_file_attachment_on_page_tree_node, id='page-tree-node'),
        pytest.param(_names_dictionary_is_stream, id='names-is-stream'),
    ],
)
def test_embedded_file_does_not_survive(pal, install):
    install(pal, _embedded_spec(pal))
    assert _payload_survives(pal)
    remove_attachments(pal)
    assert not _payload_survives(pal)


def test_property_list_name_still_resolves(pal):
    # The content stream refers to the property list by name, so the name must
    # not be left dangling.
    spec = _embedded_spec(pal)
    other = Dictionary(Type=Name.OCG, Name=String('layer'))
    pal.pages[0].obj.Resources = Dictionary(
        Properties=Dictionary(A1=Array([spec]), A2=spec, OC=other)
    )
    remove_attachments(pal)
    properties = pal.pages[0].obj.Resources.Properties
    assert len(properties.A1) == 0
    assert len(properties.A2.keys()) == 0
    assert properties.OC.Name == 'layer'


def test_preserves_unrelated_nested_af_key(pal):
    pal.Root.SomeKey = Dictionary(Deep=Array([Dictionary(AF=String('innocent'))]))
    remove_attachments(pal)
    assert pal.Root.SomeKey.Deep[0].AF == 'innocent'


def test_attachments_keeps_files_of_actions_and_media(pal):
    # Not attachments that a viewer lists: other removals cover these.
    spec = _embedded_spec(pal)
    launch = Dictionary(
        Type=Name.Annot, Subtype=Name.Link, A=Dictionary(S=Name.Launch, F=spec)
    )
    media = Dictionary(
        Type=Name.Annot,
        Subtype=Name.RichMedia,
        RichMediaContent=Dictionary(
            Assets=Dictionary(Names=Array([String('a.bin'), spec]))
        ),
    )
    pal.pages[0].obj.Annots = Array([launch, media])
    remove_attachments(pal)
    assert _payload_survives(pal)
    remove_external_access(pal)
    assert _payload_survives(pal)
    remove_multimedia(pal)
    assert not _payload_survives(pal)


# --- remove_thumbnails ---------------------------------------------------


@pytest.fixture
def pdf_with_thumbnails(pal):
    for page in pal.pages:
        page.obj.Thumb = pal.make_stream(b'fake thumbnail data')
    return pal


def test_removes_thumbnails(pdf_with_thumbnails):
    remove_thumbnails(pdf_with_thumbnails)
    for page in pdf_with_thumbnails.pages:
        assert Name.Thumb not in page.obj


def test_thumbnails_roundtrip(pdf_with_thumbnails, outpdf):
    remove_thumbnails(pdf_with_thumbnails)
    pdf_with_thumbnails.save(outpdf)
    with Pdf.open(outpdf) as out:
        assert all(Name.Thumb not in page.obj for page in out.pages)


def test_thumbnails_idempotent_and_noop(pal):
    remove_thumbnails(pal)  # no thumbnails: must not raise
    remove_thumbnails(pal)
    assert Name.Thumb not in pal.pages[0].obj


# --- remove_multimedia ---------------------------------------------------


@pytest.fixture
def pdf_with_multimedia(pal):
    """A PDF with multimedia annotations, a rendition action, and named
    renditions."""
    screen = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Screen,
            Rect=Array([0, 0, 10, 10]),
            A=pal.make_indirect(Dictionary(S=Name.Rendition)),
        )
    )
    movie = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Movie,
            Rect=Array([0, 0, 10, 10]),
            Movie=Dictionary(F=String('movie.avi')),
        )
    )
    sound = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Sound,
            Rect=Array([0, 0, 10, 10]),
            Sound=pal.make_stream(b'sounddata'),
        )
    )
    richmedia = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.RichMedia,
            Rect=Array([0, 0, 10, 10]),
            RichMediaContent=Dictionary(),
            RichMediaSettings=Dictionary(),
        )
    )
    three_d = pal.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name('/3D'), Rect=Array([0, 0, 10, 10]))
    )
    three_d[Name('/3DD')] = pal.make_stream(b'3ddata')
    pal.pages[0].obj.Annots = Array([screen, movie, sound, richmedia, three_d])

    nt = pikepdf.NameTree.new(pal)
    nt['clip'] = pal.make_indirect(Dictionary(S=Name.Rendition))
    pal.Root.Names = Dictionary(Renditions=nt.obj)
    return pal


def test_removes_rendition_action(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    screen = pdf_with_multimedia.pages[0].obj.Annots[0]
    assert screen.Subtype == Name.Screen  # annotation retained
    assert Name.A not in screen


def test_defangs_movie_annotation(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    movie = pdf_with_multimedia.pages[0].obj.Annots[1]
    assert movie.Subtype == Name.Movie
    assert Name.Movie not in movie


def test_defangs_sound_annotation(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    sound = pdf_with_multimedia.pages[0].obj.Annots[2]
    assert sound.Subtype == Name.Sound
    assert Name.Sound not in sound


def test_defangs_richmedia_annotation(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    rm = pdf_with_multimedia.pages[0].obj.Annots[3]
    assert rm.Subtype == Name.RichMedia
    assert Name.RichMediaContent not in rm
    assert Name.RichMediaSettings not in rm


def test_defangs_3d_annotation(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    three_d = pdf_with_multimedia.pages[0].obj.Annots[4]
    assert three_d.Subtype == Name('/3D')
    assert Name('/3DD') not in three_d


def test_removes_named_renditions(pdf_with_multimedia):
    remove_multimedia(pdf_with_multimedia)
    assert Name.Renditions not in pdf_with_multimedia.Root.get(Name.Names, Dictionary())


def test_removes_richmediaexecute_action(pal):
    annot = pal.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.RichMedia,
            Rect=Array([0, 0, 10, 10]),
            A=pal.make_indirect(Dictionary(S=Name.RichMediaExecute)),
        )
    )
    pal.pages[0].obj.Annots = Array([annot])
    remove_multimedia(pal)
    assert Name.A not in annot


def test_multimedia_idempotent_and_noop(pal):
    remove_multimedia(pal)  # clean PDF: must not raise
    remove_multimedia(pal)


# --- remove_web_capture --------------------------------------------------


def test_removes_web_capture(pal):
    pal.Root.SpiderInfo = Dictionary(V=String('1.0'))
    remove_web_capture(pal)
    assert Name.SpiderInfo not in pal.Root


def test_web_capture_noop(pal):
    remove_web_capture(pal)  # no SpiderInfo: must not raise
    assert Name.SpiderInfo not in pal.Root


# --- remove_private_app_data ---------------------------------------------


def test_private_app_data_removes_catalog_pieceinfo(pal):
    pal.Root.PieceInfo = Dictionary(SomeApp=Dictionary(Private=String('x')))
    remove_private_app_data(pal)
    assert Name.PieceInfo not in pal.Root


def test_private_app_data_removes_page_pieceinfo(pal):
    pal.pages[0].obj.PieceInfo = Dictionary(SomeApp=Dictionary(Private=String('x')))
    remove_private_app_data(pal)
    assert Name.PieceInfo not in pal.pages[0].obj


def test_private_app_data_subsumes_search_index(pal):
    pal.Root.PieceInfo = Dictionary(SearchIndex=Dictionary(ModID=String('abc')))
    remove_private_app_data(pal)
    assert Name.PieceInfo not in pal.Root


def _form_with_pieceinfo(pdf, **entries):
    return pdf.make_stream(
        b'',
        Type=Name.XObject,
        Subtype=Name.Form,
        BBox=Array([0, 0, 10, 10]),
        PieceInfo=Dictionary(SomeApp=Dictionary(Private=String('x'))),
        **entries,
    )


def test_private_app_data_removes_form_xobject_pieceinfo(pal):
    inner = _form_with_pieceinfo(pal)
    outer = _form_with_pieceinfo(
        pal, Resources=Dictionary(XObject=Dictionary(Inner=inner))
    )
    pal.pages[0].obj.Resources.XObject.Outer = outer
    remove_private_app_data(pal)
    assert Name.PieceInfo not in outer
    assert Name.PieceInfo not in inner
    assert outer.Subtype == Name.Form
    assert Name.Inner in outer.Resources.XObject


def test_private_app_data_removes_appearance_stream_pieceinfo(pal):
    normal = _form_with_pieceinfo(pal)
    down = _form_with_pieceinfo(pal)
    annot = _annot(
        pal, Subtype=Name.Widget, AP=Dictionary(N=normal, D=Dictionary(On=down))
    )
    remove_private_app_data(pal)
    assert Name.PieceInfo not in normal
    assert Name.PieceInfo not in down
    assert Name.N in annot.AP


def test_private_app_data_form_xobject_roundtrip(pal, outpdf):
    pal.pages[0].obj.Resources.XObject.Fm = _form_with_pieceinfo(pal)
    remove_private_app_data(pal)
    pal.save(outpdf)
    with Pdf.open(outpdf) as out:
        assert Name.PieceInfo not in out.pages[0].obj.Resources.XObject.Fm


def test_private_app_data_keeps_pieceinfo_of_other_objects(pal):
    """Only the places where the specification defines /PieceInfo are changed."""
    others = [
        pal.make_stream(b'', Subtype=Name.Image, PieceInfo=Dictionary()),
        pal.make_stream(b'', PieceInfo=Dictionary()),
        pal.make_stream(b'', Subtype=42, PieceInfo=Dictionary()),
        pal.make_indirect(Dictionary(Subtype=Name.Form, PieceInfo=Dictionary())),
    ]
    pal.Root[Name('/Junk')] = Array(others)
    remove_private_app_data(pal)
    for obj in others:
        assert Name.PieceInfo in obj


def test_private_app_data_noop(pal):
    remove_private_app_data(pal)  # no PieceInfo anywhere: must not raise
    assert Name.PieceInfo not in pal.Root


# --- remove_collection ---------------------------------------------------


def test_removes_collection(pal):
    pal.Root.Collection = Dictionary(View=Name.D)
    remove_collection(pal)
    assert Name.Collection not in pal.Root


def test_collection_noop(pal):
    remove_collection(pal)  # no Collection: must not raise
    assert Name.Collection not in pal.Root


# --- remove_search_index -------------------------------------------------


def test_removes_search_index(pal):
    pal.Root.PieceInfo = Dictionary(SearchIndex=Dictionary(ModID=String('abc')))
    remove_search_index(pal)
    assert Name.PieceInfo not in pal.Root


def test_search_index_preserves_other_pieceinfo(pal):
    pal.Root.PieceInfo = Dictionary(
        SearchIndex=Dictionary(ModID=String('abc')),
        SomeApp=Dictionary(LastModified=String('D:20240101')),
    )
    remove_search_index(pal)
    assert Name.PieceInfo in pal.Root
    assert Name.SearchIndex not in pal.Root.PieceInfo
    assert Name.SomeApp in pal.Root.PieceInfo


def test_search_index_idempotent_and_noop(pal):
    remove_search_index(pal)  # no PieceInfo: must not raise
    pal.Root.PieceInfo = Dictionary(SearchIndex=Dictionary())
    remove_search_index(pal)
    remove_search_index(pal)
    assert Name.PieceInfo not in pal.Root


# --- Sanitizer (fluent builder) ------------------------------------------


def test_sanitizer_chaining_returns_self():
    s = Sanitizer()
    assert s.remove_javascript() is s
    assert s.remove_external_access() is s
    assert s.remove_attachments() is s
    assert s.remove_thumbnails() is s
    assert s.remove_search_index() is s
    assert s.remove_multimedia() is s
    assert s.remove_web_capture() is s
    assert s.remove_private_app_data() is s
    assert s.remove_collection() is s


def test_sanitizer_applies_multimedia(pdf_with_multimedia):
    Sanitizer().remove_multimedia().apply(pdf_with_multimedia)
    movie = pdf_with_multimedia.pages[0].obj.Annots[1]
    assert Name.Movie not in movie
    assert Name.A not in pdf_with_multimedia.pages[0].obj.Annots[0]


def test_sanitizer_applies_new_structural(pal):
    pal.Root.SpiderInfo = Dictionary(V=String('1.0'))
    pal.Root.PieceInfo = Dictionary(SomeApp=Dictionary())
    pal.Root.Collection = Dictionary(View=Name.D)
    (
        Sanitizer()
        .remove_web_capture()
        .remove_private_app_data()
        .remove_collection()
        .apply(pal)
    )
    assert Name.SpiderInfo not in pal.Root
    assert Name.PieceInfo not in pal.Root
    assert Name.Collection not in pal.Root


def test_sanitizer_apply_returns_pdf(pal):
    out = Sanitizer().remove_javascript().apply(pal)
    assert out is pal


def test_sanitizer_combined_operations(pdf_with_js, resources):
    pdf = pdf_with_js
    fs = AttachedFileSpec.from_filepath(pdf, resources / 'rle.pdf')
    pdf.attachments['rle.pdf'] = fs
    pdf.pages[0].obj.Thumb = pdf.make_stream(b'thumb')
    pdf.pages[0].obj.Annots.append(
        pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Link,
                Rect=Array([0, 0, 10, 10]),
                A=Dictionary(S=Name.URI, URI=String('http://evil')),
            )
        )
    )

    (
        Sanitizer()
        .remove_javascript()
        .remove_external_access()
        .remove_attachments()
        .remove_thumbnails()
        .apply(pdf)
    )

    assert Name.JavaScript not in pdf.Root.Names
    assert len(pdf.attachments) == 0
    assert Name.Thumb not in pdf.pages[0].obj
    for annot in pdf.pages[0].obj.Annots:
        assert Name.A not in annot


def test_sanitizer_reusable_across_pdfs(resources):
    scrubber = Sanitizer().remove_javascript().remove_thumbnails()
    for _ in range(2):
        with Pdf.open(resources / 'pal.pdf') as pdf:
            nt = pikepdf.NameTree.new(pdf)
            nt['evil'] = _js_action(pdf)
            pdf.Root.Names = Dictionary(JavaScript=nt.obj)
            pdf.pages[0].obj.Thumb = pdf.make_stream(b'thumb')

            scrubber.apply(pdf)

            assert Name.JavaScript not in pdf.Root.Names
            assert Name.Thumb not in pdf.pages[0].obj


def test_sanitizer_matches_freefunctions(pdf_with_external):
    # The combined single-traversal must match calling the free functions.
    builder_result = (
        Sanitizer()
        .remove_javascript()
        .remove_external_access()
        .apply(pdf_with_external)
    )
    for annot in builder_result.pages[0].obj.Annots:
        assert Name.A not in annot


def test_sanitizer_empty_is_noop(pal):
    before = len(pal.pages)
    Sanitizer().apply(pal)
    assert len(pal.pages) == before


# --- malformed input -----------------------------------------------------


def _annot(pdf, **kwargs):
    annot = pdf.make_indirect(Dictionary(Type=Name.Annot, **kwargs))
    pdf.pages[0].obj.Annots = Array([annot])
    return annot


def _set_root(key, value):
    def setter(pdf):
        pdf.Root[key] = value(pdf) if callable(value) else value

    return setter


def _set_page(key, value):
    def setter(pdf):
        pdf.pages[0].obj[key] = value

    return setter


# Each entry corrupts one place the sanitizer reads with a value of the wrong
# type. Scalars are the interesting case: in implicit conversion mode they come
# back as Python int/bool/Decimal, which lack the pikepdf.Object interface.
_MALFORMED = {
    'openaction-int': _set_root(Name.OpenAction, 42),
    'catalog-aa-int': _set_root(Name.AA, 42),
    'catalog-aa-event-int': _set_root(Name.AA, Dictionary(O=42)),
    'page-aa-int': _set_page(Name.AA, 42),
    'page-aa-event-bool': _set_page(Name.AA, Dictionary(O=True)),
    'annots-int': _set_page(Name.Annots, 42),
    'annots-member-int': _set_page(Name.Annots, Array([42, 1.5, Name.Foo])),
    'annot-a-int': lambda pdf: _annot(pdf, Subtype=Name.Link, A=42),
    'annot-aa-int': lambda pdf: _annot(pdf, Subtype=Name.Link, AA=42),
    'annot-subtype-int': lambda pdf: _annot(pdf, Subtype=42),
    'annot-subtype-missing': lambda pdf: _annot(pdf),
    'outlines-int': _set_root(Name.Outlines, 42),
    'outlines-first-int': _set_root(Name.Outlines, Dictionary(First=42)),
    'outline-item-next-int': _set_root(
        Name.Outlines,
        lambda pdf: Dictionary(First=pdf.make_indirect(Dictionary(Next=42, A=42))),
    ),
    'acroform-int': _set_root(Name.AcroForm, 42),
    'fields-member-int': _set_root(Name.AcroForm, Dictionary(Fields=Array([42]))),
    'field-kids-int': _set_root(
        Name.AcroForm,
        lambda pdf: Dictionary(Fields=Array([Dictionary(Kids=42, A=42, AA=42)])),
    ),
    'field-kids-member-int': _set_root(
        Name.AcroForm, lambda pdf: Dictionary(Fields=Array([Dictionary(Kids=[42])]))
    ),
    'names-int': _set_root(Name.Names, 42),
    'names-js-int': _set_root(Name.Names, Dictionary(JavaScript=42)),
    'names-templates-int': _set_root(Name.Names, Dictionary(Templates=42, Pages=42)),
    'names-templates-members-int': _set_root(
        Name.Names,
        lambda pdf: Dictionary(
            Templates=Dictionary(
                Names=Array([42, 42, String('odd')]),
                Kids=Array([42, Dictionary(Names=42, Kids=42)]),
            )
        ),
    ),
    'pieceinfo-int': _set_root(Name.PieceInfo, 42),
    'page-pieceinfo-int': _set_page(Name.PieceInfo, 42),
    'af-int': _set_root(Name.AF, 42),
    'af-member-int': _set_root(Name.AF, Array([42, Dictionary(EF=42)])),
    'indirect-scalars': lambda pdf: pdf.Root.__setitem__(
        Name('/Junk'), Array([pdf.make_indirect(42), pdf.make_indirect(1.5)])
    ),
}


def _full_sanitizer():
    return (
        Sanitizer()
        .remove_javascript()
        .remove_external_access()
        .remove_attachments()
        .remove_thumbnails()
        .remove_search_index()
        .remove_multimedia()
        .remove_web_capture()
        .remove_private_app_data()
        .remove_collection()
    )


_ALL_OPERATIONS = [
    remove_javascript,
    remove_external_access,
    remove_attachments,
    remove_thumbnails,
    remove_search_index,
    remove_multimedia,
    remove_web_capture,
    remove_private_app_data,
    remove_collection,
    lambda pdf: _full_sanitizer().apply(pdf),
]


@pytest.mark.parametrize('corrupt', _MALFORMED.values(), ids=_MALFORMED.keys())
def test_malformed_input_tolerated(pal, corrupt):
    corrupt(pal)
    for operation in _ALL_OPERATIONS:
        operation(pal)


@pytest.mark.parametrize('mode', ['implicit', 'explicit'])
def test_sanitizer_independent_of_conversion_mode(resources, mode):
    with Pdf.open(resources / 'pal.pdf', conversion_mode=mode) as pdf:
        annot = _link_with_next(pdf, Array([42, _js_action(pdf)]))
        _full_sanitizer().apply(pdf)
        assert Name.Next not in annot.A


def test_sanitizer_restores_caller_conversion_mode(pal):
    before = pikepdf.get_object_conversion_mode()
    _full_sanitizer().apply(pal)
    remove_javascript(pal)
    assert pikepdf.get_object_conversion_mode() == before


# --- cross-cutting -------------------------------------------------------


def test_all_three_any_order(pdf_with_js, resources):
    pdf = pdf_with_js
    fs = AttachedFileSpec.from_filepath(pdf, resources / 'rle.pdf')
    pdf.attachments['rle.pdf'] = fs
    pdf.pages[0].obj.Annots.append(
        pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Link,
                Rect=Array([0, 0, 10, 10]),
                A=Dictionary(S=Name.URI, URI=String('http://evil')),
            )
        )
    )

    remove_external_access(pdf)
    remove_attachments(pdf)
    remove_javascript(pdf)

    assert len(pdf.attachments) == 0
    assert Name.JavaScript not in pdf.Root.Names
    for annot in pdf.pages[0].obj.Annots:
        assert Name.A not in annot


def test_functions_return_none(pal):
    assert remove_javascript(pal) is None
    assert remove_attachments(pal) is None
    assert remove_external_access(pal) is None
    assert remove_thumbnails(pal) is None
    assert remove_search_index(pal) is None
    assert remove_multimedia(pal) is None
    assert remove_web_capture(pal) is None
    assert remove_private_app_data(pal) is None
    assert remove_collection(pal) is None


def test_public_api_exports():
    assert 'sanitize' in pikepdf.__all__
    assert pikepdf.sanitize.remove_javascript is remove_javascript
    assert set(pikepdf.sanitize.__all__) == {
        'Sanitizer',
        'remove_attachments',
        'remove_collection',
        'remove_external_access',
        'remove_javascript',
        'remove_multimedia',
        'remove_private_app_data',
        'remove_search_index',
        'remove_thumbnails',
        'remove_web_capture',
    }
