# SPDX-FileCopyrightText: 2025 Dominick Johnson
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

import pytest

import pikepdf
from pikepdf import Array, Dictionary, FormFieldFlag, Name, Pdf, String, as_decimal
from pikepdf.form import (
    CheckboxField,
    ChoiceField,
    DefaultAppearanceStreamGenerator,
    ExtendedAppearanceStreamGenerator,
    Form,
    RadioButtonGroup,
    TextField,
)


@pytest.fixture
def form(resources):
    with Pdf.open(resources / 'form.pdf') as pdf:
        yield pdf


@pytest.fixture
def dd0293(resources):
    """This is a real-world fillable form with significantly more complexity than the
    basic example form above. It has examples of:

    * Choice fields
    * Digital signature fields
    * Multi-line text fields
    * Fields with an alternate name
    """
    with Pdf.open(resources / 'form_dd0293.pdf') as pdf:
        yield pdf


@pytest.fixture
def va210966(resources):
    """This is a real-world fillable form with significantly more complexity than the
    basic example form above. It has examples of:

    * Combed text fields
    * Radio buttons with parent fields
    * Digital signature fields
    * Fields with an alternate name
    """
    with Pdf.open(resources / 'form_210966.pdf') as pdf:
        yield pdf


def test_form_getitem(form):
    f = Form(form)
    assert isinstance(f['Text1'], TextField)
    assert isinstance(f['Check Box3'], CheckboxField)
    assert isinstance(f['Group4'], RadioButtonGroup)


def test_form_items(form):
    f = Form(form)
    d = dict(f.items())
    assert isinstance(d['Text1'], TextField)
    assert isinstance(d['Check Box3'], CheckboxField)
    assert isinstance(d['Group4'], RadioButtonGroup)


def test_form_items_radio_group_outside_field_tree(form, dd0293):
    with pytest.warns(pikepdf.PageCopyWarning):
        dd0293.pages.extend(form.pages)

    f = Form(dd0293)
    (group,) = [field for name, field in f.items() if name == 'Group4']
    assert group is f['Group4']
    assert [option.on_value for option in group.options] == [
        Name('/Choice1'),
        Name('/Choice2'),
    ]


def test_text(form):
    f = Form(form)
    field = f['Text1']
    assert field.is_multiline is False
    assert field.is_required is False
    assert field.value == ''
    field.value = 'Stuff'
    assert field.value == 'Stuff'
    assert f._acroform.needs_appearances


@pytest.mark.parametrize('value', ['a\nb', 'a\rb', 'a\r\nb'])
def test_text_single_line_drops_line_breaks(form, value):
    """A single-line field holds no line break, whichever one it is given.

    A field value separates its lines with CR, LF or CRLF, so text taken from
    a CRLF source left a CR in a single-line field.
    """
    field = Form(form)['Text1']
    assert field.is_multiline is False
    field.value = value
    assert field.value == 'ab'


def test_text_multiline_keeps_line_breaks(dd0293):
    """A multiline field keeps the line break it is given."""
    field = Form(dd0293)['form1[0].page2[0].TextField4[0]']
    assert field.is_multiline is True
    field.value = 'line1\r\nline2'
    assert field.value == 'line1\r\nline2'


def test_checkbox(form):
    f = Form(form)
    field = f['Check Box3']
    assert field.checked is False
    assert field.on_value == Name.Yes
    field.checked = True
    assert field.checked is True
    assert field._field.obj.AS == Name.Yes
    field.checked = False
    assert field.checked is False


def _make_checkbox_pdf(*on_states):
    """A checkbox field whose widgets are its /Kids, one for each on state."""
    pdf = Pdf.new()
    page = pdf.add_blank_page()
    field = pdf.make_indirect(Dictionary(FT=Name.Btn, T=String('agree'), V=Name.Off))
    widgets = [
        pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                Rect=[0, 20 * i, 10, 20 * i + 10],
                Parent=field,
                AS=Name.Off,
                AP=Dictionary(
                    N=Dictionary(
                        {on: pdf.make_stream(b''), '/Off': pdf.make_stream(b'')}
                    )
                ),
            )
        )
        for i, on in enumerate(on_states)
    ]
    field.Kids = Array(widgets)
    pdf.Root.AcroForm = pdf.make_indirect(Dictionary(Fields=[field]))
    page.Annots = Array(widgets)
    return pdf


@pytest.mark.parametrize('widget_count', [1, 2])
def test_checkbox_with_separate_widgets(widget_count):
    pdf = _make_checkbox_pdf(*['/Yes'] * widget_count)
    field = Form(pdf)['agree']
    widgets = pdf.Root.AcroForm.Fields[0].Kids
    assert isinstance(field, CheckboxField)
    assert set(field.states) == {Name.Yes, Name.Off}
    assert field.on_value == Name.Yes
    field.checked = True
    assert field.checked is True
    assert field.value == Name.Yes
    assert [w.AS for w in widgets] == [Name.Yes] * widget_count
    field.checked = False
    assert field.checked is False
    assert [w.AS for w in widgets] == [Name.Off] * widget_count


def test_checkbox_widgets_with_different_on_states():
    pdf = _make_checkbox_pdf('/A', '/B')
    field = Form(pdf)['agree']
    assert set(field.states) == {Name.A, Name.B, Name.Off}
    field.checked = True
    # Only the widgets that have the chosen state can show it.
    assert field.value == Name.A
    assert [w.AS for w in pdf.Root.AcroForm.Fields[0].Kids] == [Name.A, Name.Off]


@pytest.mark.parametrize('bare_index', [0, 1])
def test_checkbox_widget_without_appearance(bare_index):
    # A widget with an empty /Rect need not have an /AP (ISO 32000-2, 12.5.2)
    pdf = _make_checkbox_pdf('/Yes', '/Yes')
    widgets = pdf.Root.AcroForm.Fields[0].Kids
    bare, normal = widgets[bare_index], widgets[1 - bare_index]
    bare.Rect = Array([0, 0, 0, 0])
    del bare.AP
    del bare.AS
    field = Form(pdf)['agree']
    assert set(field.states) == {Name.Yes, Name.Off}
    field.checked = True
    assert field.value == Name.Yes
    assert normal.AS == Name.Yes
    field.checked = False
    assert field.value == Name.Off
    assert normal.AS == Name.Off
    assert Name.AS not in bare


def test_checkbox_parent_of_other_fields():
    # Kids with a /T are fields in their own right, not widgets of the parent
    pdf = _make_checkbox_pdf('/Yes', '/Yes')
    parent = pdf.Root.AcroForm.Fields[0]
    for name, kid in zip('ab', parent.Kids, strict=True):
        kid.T = String(name)
    form = Form(pdf)
    with pytest.raises(RuntimeError, match='no on state'):
        form['agree'].checked = True
    assert parent.V == Name.Off
    assert [kid.AS for kid in parent.Kids] == [Name.Off, Name.Off]
    form['agree.a'].checked = True
    assert [kid.AS for kid in parent.Kids] == [Name.Yes, Name.Off]


def test_radio(form):
    f = Form(form)
    field = f['Group4']
    assert field.value is None
    assert field.selected is None
    assert len(field.states) == 2
    assert len(field.options) == 2
    assert Name('/Choice1') in field.states
    assert Name('/Choice2') in field.states
    assert field.options[0].on_value == Name('/Choice1')
    assert field.options[1].on_value == Name('/Choice2')
    assert not field.options[0].checked
    assert not field.options[1].checked
    # Set value directly
    field.value = Name('/Choice1')
    assert field.value == Name('/Choice1')
    assert field.options[0].checked
    assert not field.options[1].checked
    assert field.options[0]._annot_dict.AS == Name('/Choice1')
    assert field.options[1]._annot_dict.AS == Name('/Off')
    # Using `group.selected`
    field.selected = field.options[1]
    assert field.value == Name('/Choice2')
    assert not field.options[0].checked
    assert field.options[1].checked
    assert field.options[0]._annot_dict.AS == Name('/Off')
    assert field.options[1]._annot_dict.AS == Name('/Choice2')
    # Using `option.select`
    field.options[0].select()
    assert field.value == Name('/Choice1')
    assert field.options[0].checked
    assert not field.options[1].checked
    assert field.options[0]._annot_dict.AS == Name('/Choice1')
    assert field.options[1]._annot_dict.AS == Name('/Off')
    # Using `option.checked`
    field.options[1].checked = True
    assert field.value == Name('/Choice2')
    assert not field.options[0].checked
    assert field.options[1].checked
    assert field.options[0]._annot_dict.AS == Name('/Off')
    assert field.options[1]._annot_dict.AS == Name('/Choice2')
    # We don't support directly unchecking a radio button
    with pytest.raises(ValueError):
        field.options[1].checked = False


def test_radio_uncheck_unselected_option_keeps_selection(form):
    f = Form(form)
    field = f['Group4']
    # Allow toggling off, so unchecking is not rejected
    field._field.obj.Ff = int(field._field.obj.Ff) & ~int(
        FormFieldFlag.btn_no_toggle_off
    )
    assert field.can_toggle_off
    field.options[1].checked = True
    field.options[0].checked = False
    assert field.value == Name('/Choice2')
    assert field.options[1].checked
    # Unchecking the selected option still clears the group
    field.options[1].checked = False
    assert field.value == Name.Off


def test_radio_with_parent(va210966):
    f = Form(va210966)
    field = f['F[0].Page_1[0].RadioButtonList[1]']
    assert field.value == Name.Off
    assert field.selected is None
    assert len(field.states) == 7
    assert len(field.options) == 7
    assert Name('/0') in field.states
    assert Name('/6') in field.states
    assert field.options[0].on_value == Name('/0')
    assert field.options[6].on_value == Name('/6')
    assert not field.options[0].checked
    assert not field.options[6].checked
    # Set value directly
    field.value = Name('/0')
    assert field.value == Name('/0')
    assert field.options[0].checked
    assert field.options[0]._annot_dict.AS == Name('/0')
    # Using `group.selected`
    field.selected = field.options[1]
    assert field.value == Name('/1')
    assert not field.options[0].checked
    assert field.options[1].checked
    assert field.options[0]._annot_dict.AS == Name('/Off')
    assert field.options[1]._annot_dict.AS == Name('/1')
    # Using `option.select`
    field.options[2].select()
    assert field.value == Name('/2')
    assert field.options[2].checked
    assert not field.options[1].checked
    assert field.options[2]._annot_dict.AS == Name('/2')
    assert field.options[1]._annot_dict.AS == Name('/Off')
    # Using `option.checked`
    field.options[3].checked = True
    assert field.value == Name('/3')
    assert not field.options[2].checked
    assert field.options[3].checked
    assert field.options[2]._annot_dict.AS == Name('/Off')
    assert field.options[3]._annot_dict.AS == Name('/3')


def _merged_radio_button(pdf, **entries):
    """A radio button whose field and widget are the same dictionary."""
    appearance = pdf.make_stream(b'', Type=Name.XObject, Subtype=Name.Form)
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Annot,
            Subtype=Name.Widget,
            Rect=[0, 0, 20, 20],
            AS=Name.Off,
            AP=Dictionary(N=Dictionary(Yes=appearance, Off=appearance)),
            **entries,
        )
    )


@pytest.fixture(params=[False, True], ids=['top level', 'with parent'])
def merged_radio(request):
    """A form with one radio button that has no /Kids, and the button itself."""
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        entries = dict(FT=Name.Btn, Ff=int(FormFieldFlag.btn_radio))
        if request.param:
            button = _merged_radio_button(pdf, T=String('agree'), **entries)
            top = pdf.make_indirect(Dictionary(T=String('group'), Kids=[button]))
            button.Parent = top
            name = 'group.agree'
        else:
            top = button = _merged_radio_button(pdf, T=String('agree'), **entries)
            name = 'agree'
        page.Annots = pdf.make_indirect(Array([button]))
        pdf.Root.AcroForm = pdf.make_indirect(Dictionary(Fields=[top]))
        yield Form(pdf)[name], button


def test_radio_merged_with_widget(merged_radio):
    field, button = merged_radio
    assert isinstance(field, RadioButtonGroup)
    assert field.states == (Name.Yes,)
    assert len(field.options) == 1
    assert field.options[0].on_value == Name.Yes
    assert field.selected is None
    assert not field.options[0].checked
    # Set value directly
    field.value = Name.Yes
    assert (button.V, button.AS) == (Name.Yes, Name.Yes)
    assert field.options[0].checked
    assert field.selected is not None
    assert field.selected.on_value == Name.Yes
    # Uncheck it again
    field.options[0].checked = False
    assert (button.V, button.AS) == (Name.Off, Name.Off)
    assert field.selected is None
    # Using `option.select`
    field.options[0].select()
    assert (button.V, button.AS) == (Name.Yes, Name.Yes)


@pytest.mark.parametrize('appearance', [None, 'empty', 'stream'])
def test_radio_merged_without_appearance_states(merged_radio, appearance):
    field, button = merged_radio
    if appearance is None:
        del button.AP
    elif appearance == 'empty':
        button.AP = Dictionary()
    else:
        button.AP = Dictionary(N=button.AP.N.Yes)
    assert field.states == ()
    assert field.options == ()
    button.V = Name.Yes
    assert field.selected is None


def test_choice(dd0293):
    f = Form(dd0293)
    field = f['form1[0].page1[0].#subform[2].DropDownList1[5]']
    assert isinstance(field, ChoiceField)
    assert field.is_combobox
    assert not field.is_multiselect
    assert not field.allow_edit
    assert field.value is None
    assert field.options[1].display_value == 'SPC1/E-1'
    assert field.options[1].export_value == 'SPC1/E-1'
    assert not field.options[1].selected
    field.value = 'SPC1/E-1'
    assert field.value == 'SPC1/E-1'
    assert f._acroform.needs_appearances
    assert field.options[1].selected
    with pytest.raises(ValueError):
        field.value = 'PVT/E-1'
    field.options[2].select()
    assert field.value == 'SPC2/E-2'


def test_choice_malformed_opt(dd0293):
    """A /Opt that is not an array must not raise; the field has no options."""
    f = Form(dd0293)
    field = f['form1[0].page1[0].#subform[2].DropDownList1[5]']
    field._field.obj.Opt = String('not an array')
    assert field.options == ()
    assert field.selected is None or field.selected.export_value == field.value


@pytest.mark.parametrize('opt', [None, String('not an array')])
def test_choice_set_value_missing_or_malformed_opt(dd0293, opt):
    """Without valid options, a non-editable choice field rejects any value."""
    f = Form(dd0293)
    field = f['form1[0].page1[0].#subform[2].DropDownList1[5]']
    assert not field.allow_edit
    if opt is None:
        del field._field.obj.Opt
    else:
        field._field.obj.Opt = opt
    with pytest.raises(ValueError, match="Not a valid option.*'SPC1/E-1'"):
        field.value = 'SPC1/E-1'
    assert field.value is None


def test_signature_stamp(resources, dd0293):
    f = Form(dd0293)
    field = f['form1[0].page2[0].SignatureField1[0]']
    with Pdf.open(resources / 'pike-jp2.pdf') as sig_pdf:
        xobj_name = field.stamp_overlay(sig_pdf.pages[0])
    assert xobj_name in dd0293.pages[1].Resources.XObject
    stream = dd0293.pages[1].Contents.read_bytes()
    assert bytes(xobj_name) + b' Do' in stream


def test_signature_stamp_expand(resources, va210966):
    f = Form(va210966)
    field = f['F[0].#subform[1].Digital_Signature[0]']
    with Pdf.open(resources / 'pike-jp2.pdf') as sig_pdf:
        xobj_name = field.stamp_overlay(sig_pdf.pages[0], expand_rect=(0, 17))
    assert xobj_name in va210966.pages[1].Resources.XObject
    stream = va210966.pages[1].Contents.read_bytes()
    assert bytes(xobj_name) + b' Do' in stream


def test_signature_stamp_once_when_annot_names_page(resources, dd0293):
    """A widget whose /P names its page is stamped once, not twice."""
    f = Form(dd0293)
    field = f['form1[0].page2[0].SignatureField1[0]']
    annot = f._acroform.get_annotations_for_field(field._field)[0]
    annot.obj.P = dd0293.pages[1].obj
    xobjects = dd0293.pages[1].Resources.get(Name.XObject)
    xobjects_before = set(xobjects.keys()) if xobjects is not None else set()
    with Pdf.open(resources / 'pike-jp2.pdf') as sig_pdf:
        xobj_name = field.stamp_overlay(sig_pdf.pages[0])
    added = set(dd0293.pages[1].Resources.XObject.keys()) - xobjects_before
    assert added == {str(xobj_name)}
    stream = dd0293.pages[1].Contents.read_bytes()
    assert stream.count(bytes(xobj_name) + b' Do') == 1


def test_default_appearance_generator_text(form):
    f = Form(form, DefaultAppearanceStreamGenerator)
    field = f['Text1']
    field.value = 'Stuff'
    assert field.value == 'Stuff'
    assert not f._acroform.needs_appearances
    stream = field._field.obj.AP.N.read_bytes()
    assert field._field.default_appearance in stream
    assert b"(Stuff)" in stream


def test_extended_appearance_generator_multiline_text(dd0293):
    text = (
        "Manual Break:\n"
        "This is a really long line designed to trigger a line break in the word-wrap "
        "code. It should totally be long enough to break to the second line. If not, "
        "we'll just type some more nonsense. Nonsense is actually sometimes quite "
        "useful. You might think I'm stalling, but actually, I'm filibustering. They're "
        "totally different things. *Wink* *Nod* *Nod off*"
    )
    f = Form(dd0293, ExtendedAppearanceStreamGenerator)
    field = f['form1[0].page2[0].TextField4[0]']
    field.value = text
    assert field.value == text
    assert not f._acroform.needs_appearances
    appearance = field._field.obj.AP.N
    assert appearance.Type == Name.XObject
    assert appearance.Subtype == Name.Form
    stream = appearance.read_bytes()
    assert field._field.default_appearance in stream
    assert b"Manual" in stream
    assert b"nonsense" in stream


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'leading, line_spacing',
    [
        (1150, Decimal('11.5')),  # The full line spacing, in glyph space
        (33, 10),  # Only the gap between lines, so the font size is used
    ],
)
def test_multiline_font_leading_is_in_glyph_space(
    leading, line_spacing, conversion_mode
):
    with _make_multiline_text_field_pdf(100, conversion_mode=conversion_mode) as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.FontDescriptor.Leading = leading
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = 'A\nB'
        [inst] = pikepdf.parse_content_stream(field._field.obj.AP.N, 'TL')
        assert pikepdf.unbox(inst.operands[0]) == line_spacing


def test_extended_appearance_generator_explicit_mode(va210966):
    """Appearance generation lays out text with numbers, in either mode.

    The /DA font size and the font's glyph widths are read from PDF objects;
    in explicit conversion mode those must still be usable as numbers.
    """
    with pikepdf.explicit_conversion():
        f = Form(va210966, ExtendedAppearanceStreamGenerator)
        field = f['F[0].Page_1[0].Veterans_First_Name[0]']
        field.value = 'Nemo'
        assert field.value == 'Nemo'
        stream = field._field.obj.AP.N.read_bytes()
        assert b"(N)" in stream


def test_extended_appearance_generator_combed_text(va210966):
    f = Form(va210966, ExtendedAppearanceStreamGenerator)
    field = f['F[0].Page_1[0].Veterans_First_Name[0]']
    field.value = 'Nemo'
    assert field.value == 'Nemo'
    assert not f._acroform.needs_appearances
    stream = field._field.obj.AP.N.read_bytes()
    assert field._field.default_appearance in stream
    assert b"(N)" in stream
    assert b"(e)" in stream
    assert b"(m)" in stream
    assert b"(o)" in stream
    assert b"] TJ" in stream


def _make_text_field_pdf(
    max_length,
    *,
    combed,
    conversion_mode,
    child_max_length=None,
    multiline=False,
    da='/Helv 12 Tf 0 g',
):
    with Pdf.new() as pdf:
        page = pdf.add_blank_page()
        parent = pdf.make_indirect(Dictionary(FT=Name.Tx, T=String('parent')))
        if max_length is not None:
            parent.MaxLen = max_length
        if combed:
            parent.Ff = int(FormFieldFlag.tx_comb)
        if multiline:
            parent.Ff = int(FormFieldFlag.tx_multiline)

        descriptor = pdf.make_indirect(
            Dictionary(
                Type=Name.FontDescriptor,
                FontName=Name.Helvetica,
                Flags=32,
                FontBBox=[-166, -225, 1000, 931],
                ItalicAngle=0,
                Ascent=718,
                Descent=-207,
                CapHeight=718,
                StemV=88,
            )
        )
        font = pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Helvetica,
                Encoding=Name.WinAnsiEncoding,
                FirstChar=65,
                LastChar=69,
                Widths=[667, 667, 722, 722, 667],
                FontDescriptor=descriptor,
            )
        )
        resources = Dictionary(Font=Dictionary(Helv=font))
        bbox = [0, 0, 120, 20]
        appearance = pdf.make_stream(
            b'/Tx BMC q BT /Helv 12 Tf 0 g 3 10 Td (AB) Tj ET Q EMC\n',
            Type=Name.XObject,
            Subtype=Name.Form,
            BBox=bbox,
            Resources=resources,
        )
        widget = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                T=String('code'),
                Parent=parent,
                P=page.obj,
                Rect=bbox,
                V=String('AB'),
                AP=Dictionary(N=appearance),
            )
        )
        if child_max_length is not None:
            widget.MaxLen = 1234 if child_max_length == 'null' else child_max_length
        parent.Kids = Array([widget])
        page.obj.Annots = Array([widget])
        pdf.Root.AcroForm = pdf.make_indirect(
            Dictionary(
                Fields=[parent],
                DA=String(da),
                DR=resources,
                NeedAppearances=False,
            )
        )
        stream = BytesIO()
        pdf.save(stream)

    data = stream.getvalue()
    if child_max_length == 'null':
        # qpdf omits null dictionary entries when saving. The replacement
        # keeps the xref offsets valid and leaves a literal null in the input.
        assert data.count(b'/MaxLen 1234') == 1
        data = data.replace(b'/MaxLen 1234', b'/MaxLen null')
    return Pdf.open(BytesIO(data), conversion_mode=conversion_mode)


def _make_multiline_text_field_pdf(box_width, *, conversion_mode):
    """A multiline text field `box_width` points wide, in 10pt Helvetica.

    The font carries the real Helvetica widths for the space and the letters the wrap
    tests use, so the layout can be measured by hand: `AA` is 13.34pt wide and a space
    is 2.78pt.
    """
    with Pdf.new() as pdf:
        page = pdf.add_blank_page()
        descriptor = pdf.make_indirect(
            Dictionary(
                Type=Name.FontDescriptor,
                FontName=Name.Helvetica,
                Flags=32,
                FontBBox=[-166, -225, 1000, 931],
                ItalicAngle=0,
                Ascent=718,
                Descent=-207,
                CapHeight=718,
                StemV=88,
                MissingWidth=0,
            )
        )
        widths = [0] * (ord('C') - ord(' ') + 1)
        for char, width in ((' ', 278), ('A', 667), ('B', 667), ('C', 722)):
            widths[ord(char) - ord(' ')] = width
        font = pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Helvetica,
                Encoding=Name.WinAnsiEncoding,
                FirstChar=ord(' '),
                LastChar=ord('C'),
                Widths=widths,
                FontDescriptor=descriptor,
            )
        )
        resources = Dictionary(Font=Dictionary(Helv=font))
        bbox = [0, 0, box_width, 60]
        appearance = pdf.make_stream(
            b'/Tx BMC q BT /Helv 10 Tf 0 g 3 10 Td (A) Tj ET Q EMC\n',
            Type=Name.XObject,
            Subtype=Name.Form,
            BBox=bbox,
            Resources=resources,
        )
        widget = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                FT=Name.Tx,
                T=String('body'),
                P=page.obj,
                Rect=bbox,
                V=String('A'),
                DA=String('/Helv 10 Tf 0 g'),
                AP=Dictionary(N=appearance),
                Ff=int(FormFieldFlag.tx_multiline),
            )
        )
        page.obj.Annots = Array([widget])
        pdf.Root.AcroForm = pdf.make_indirect(
            Dictionary(
                Fields=[widget],
                DA=String('/Helv 10 Tf 0 g'),
                DR=resources,
                NeedAppearances=False,
            )
        )
        stream = BytesIO()
        pdf.save(stream)

    return Pdf.open(BytesIO(stream.getvalue()), conversion_mode=conversion_mode)


def _lines_drawn(appearance):
    """The text of each line the appearance stream shows, in order."""
    return [
        b''.join(bytes(part) for part in inst.operands[0])
        for inst in pikepdf.parse_content_stream(appearance, 'TJ')
    ]


@pytest.mark.parametrize(
    'encoding, encoded_e_acute',
    [
        (Name.WinAnsiEncoding, b'\xe9'),
        (Name.MacRomanEncoding, b'\x8e'),
        (Name.PDFDocEncoding, b'\xe9'),
    ],
)
def test_multiline_text_replaces_unencodable_characters(encoding, encoded_e_acute):
    # None of these encodings has U+0105. Only that character is replaced.
    with _make_multiline_text_field_pdf(100, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.Encoding = encoding
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = 'A\u0105\u00e9\nB'
        assert field.value == 'A\u0105\u00e9\nB'
        assert _lines_drawn(field._field.obj.AP.N) == [b'A?' + encoded_e_acute, b'B']


def test_combed_text_replaces_unencodable_characters():
    with _make_text_field_pdf(4, combed=True, conversion_mode='implicit') as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'A\u0105\u00e9B'
        assert field.value == 'A\u0105\u00e9B'
        [inst] = pikepdf.parse_content_stream(field._field.obj.AP.N, 'TJ')
        drawn = [bytes(part) for part in inst.operands[0] if isinstance(part, String)]
        assert drawn == [b'A', b'?', b'\xe9', b'B']


@pytest.mark.parametrize(
    'differences, expected',
    [
        ([65, Name.A], [b'A?', b'B']),
        ([1, Name.question, 65, Name.A], [b'A\x01', b'B']),
    ],
    ids=['ascii', 'question-remapped'],
)
def test_multiline_text_replaces_characters_missing_from_differences(
    differences, expected
):
    # Without a /BaseEncoding, encode() skips a character it cannot map
    with _make_multiline_text_field_pdf(100, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.Encoding = Dictionary(
            Type=Name.Encoding, Differences=differences
        )
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = 'A\u0105\nB'
        assert field.value == 'A\u0105\nB'
        assert _lines_drawn(field._field.obj.AP.N) == expected


def test_multiline_text_draws_micro_sign_with_mu():
    # Acrobat's Helv font has no /BaseEncoding and lists code 181 as /mu
    with _make_multiline_text_field_pdf(100, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.Encoding = Dictionary(
            Type=Name.Encoding, Differences=[180, Name.acute, Name.mu]
        )
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = '5 \u00b5m'
        assert _lines_drawn(field._field.obj.AP.N) == [b'5 \xb5m']


def test_multiline_text_replaces_characters_whose_code_is_reassigned():
    # Code 128 is the Euro sign in WinAnsiEncoding, but draws e-acute here
    with _make_multiline_text_field_pdf(100, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.Encoding = Dictionary(
            Type=Name.Encoding,
            BaseEncoding=Name.WinAnsiEncoding,
            Differences=[128, Name.eacute],
        )
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = '10\u20ac'
        assert field.value == '10\u20ac'
        assert _lines_drawn(field._field.obj.AP.N) == [b'10?']


def test_combed_text_replaces_characters_missing_from_differences():
    with _make_text_field_pdf(4, combed=True, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.DR.Font.Helv.Encoding = Dictionary(
            Type=Name.Encoding, Differences=[65, Name.A]
        )
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'A\u0105B'
        [inst] = pikepdf.parse_content_stream(field._field.obj.AP.N, 'TJ')
        drawn = [bytes(part) for part in inst.operands[0] if isinstance(part, String)]
        assert drawn == [b'A', b'?', b'B']


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'box_width, text, expected',
    [
        # 'AA' is 13.34pt wide and fits, but a space ahead of it made 16.12pt and the
        # line wrapped before a word had been put on it, drawing an empty line first.
        (15, 'AA', [b'AA']),
        # 'AA BB' is 29.46pt wide. Both fit, with or without a point to spare.
        (29.5, 'AA BB', [b'AA BB']),
        (31, 'AA BB', [b'AA BB']),
        # One word per line here, and the second line is not charged for a space it
        # does not draw either.
        (20, 'AA BB', [b'AA', b'BB']),
        (31, 'AA BB CC', [b'AA BB', b'CC']),
    ],
    ids=['single-word', 'exact-fit', 'spare-point', 'wrapped', 'wrapped-three'],
)
def test_multiline_wrap_charges_no_space_before_a_line_s_first_word(
    conversion_mode, box_width, text, expected
):
    # A space is drawn between two words, so the width of a line is the words plus one
    # space for each gap. Every line was measured with one space too many, which
    # wrapped a word that would have fit and, on a line with nothing on it yet, drew an
    # empty line before the word.
    with _make_multiline_text_field_pdf(
        box_width, conversion_mode=conversion_mode
    ) as pdf:
        form = Form(pdf, ExtendedAppearanceStreamGenerator)
        field = form['body']
        field.value = text

        assert _lines_drawn(field.obj.AP.N) == expected


def test_multiline_text_wraps_in_a_font_without_widths(form):
    # Form fields commonly use Helvetica, one of the standard 14 fonts, and leave out
    # its /Widths. Each letter counted as zero wide, so no line was ever wrapped.
    f = Form(form, ExtendedAppearanceStreamGenerator)
    field = f['Text1']
    field.obj.Ff = int(FormFieldFlag.tx_multiline)
    assert Name.Widths not in form.Root.AcroForm.DR.Font.Helv
    field.obj.Rect = [0, 0, 100, 100]
    field.value = 'The quick brown fox jumps over the lazy dog'
    assert _lines_drawn(field.obj.AP.N) == [
        b'The quick brown',
        b'fox jumps over the',
        b'lazy dog',
    ]


def test_combed_text_is_centered_in_a_font_without_widths(form):
    f = Form(form, ExtendedAppearanceStreamGenerator)
    field = f['Text1']
    field.obj.Ff = int(FormFieldFlag.tx_comb)
    field.obj.MaxLen = 2
    field.obj.Rect = [0, 0, 48, 20]
    field.value = 'iW'
    [inst] = pikepdf.parse_content_stream(field.obj.AP.N, 'TJ')
    # The cells are 24pt, or 2000 units at 12pt. An i is 222 units wide, a W is 944.
    assert list(inst.operands[0])[::2] == [-889, -1417]


@pytest.fixture(
    params=[None, DefaultAppearanceStreamGenerator, ExtendedAppearanceStreamGenerator],
    ids=['deferred', 'default', 'extended'],
)
def text_appearance_generator(request):
    return request.param


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'child_max_length, expected_limit',
    [(None, 4), ('null', 4), (2, 2)],
    ids=['inherited', 'literal-null', 'overridden'],
)
def test_combed_text_inherits_max_length(
    text_appearance_generator, conversion_mode, child_max_length, expected_limit
):
    with _make_text_field_pdf(
        4,
        combed=True,
        conversion_mode=conversion_mode,
        child_max_length=child_max_length,
    ) as pdf:
        form = Form(pdf, text_appearance_generator)
        field = form['parent.code']
        assert field.is_combed
        assert type(field.max_length) is int
        assert field.max_length == expected_limit

        value = 'ABCDE'
        field.value = value
        expected_text = value[:expected_limit]
        assert field.value == expected_text
        assert form.needs_appearances is (text_appearance_generator is None)
        stream = field.obj.AP.N.read_bytes()
        if text_appearance_generator is ExtendedAppearanceStreamGenerator:
            assert b'] TJ' in stream
            assert all(f'({char})'.encode() in stream for char in expected_text)
            assert f'({value[expected_limit]})'.encode() not in stream
        elif text_appearance_generator is DefaultAppearanceStreamGenerator:
            assert f'({expected_text}) Tj'.encode() in stream


def _text_positions(appearance):
    """Return the start of each line drawn, with its font size and its text."""
    x = y = leading = size = 0
    lines = []
    for operands, operator in pikepdf.parse_content_stream(appearance):
        operands = [pikepdf.unbox(operand) for operand in operands]
        match str(operator):
            case 'Tf':
                size = operands[1]
            case 'TL':
                leading = operands[0]
            case 'Tm':
                x, y = operands[4:]
            case 'Td':
                x, y = x + operands[0], y + operands[1]
            case 'T*':
                y -= leading
            case 'Tj' | 'TJ':
                shown = operands[0][0] if str(operator) == 'TJ' else operands[0]
                lines.append((float(x), float(y), float(size), bytes(shown)))
    return lines


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize('quadding, x', [(0, 1), (1, 51.996), (2, 102.992), (7, 1)])
def test_single_line_alignment(conversion_mode, quadding, x):
    with _make_text_field_pdf(
        None, combed=False, conversion_mode=conversion_mode
    ) as pdf:
        # Quadding is inherited from the form
        pdf.Root.AcroForm.Q = quadding
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'AB'
        # The field is 120pt wide, with a margin of 1pt, and the text is 16.008pt
        assert _text_positions(field.obj.AP.N) == [(x, 5.2, 12, b'AB')]


def test_single_line_alignment_keeps_the_start_of_long_text():
    with _make_text_field_pdf(None, combed=False, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.Q = 2
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'A' * 20
        assert _text_positions(field.obj.AP.N) == [(1, 5.2, 12, b'A' * 20)]


def test_single_line_alignment_keeps_the_rest_of_the_appearance():
    with _make_text_field_pdf(None, combed=False, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.Q = 2
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        appearance = field.obj.AP.N
        appearance.write(b'0 0 120 20 re S\n' + appearance.read_bytes() + b'0 0 m\n')
        appearance.Matrix = [0, 1, -1, 0, 0, 0]
        for value in 'A', 'AB':
            field.value = value
        content = field.obj.AP.N.read_bytes()
        assert content.startswith(b'0 0 120 20 re\nS\n/Tx BMC')
        assert content.endswith(b'EMC\n0 0 m')
        assert content.count(b'Tj') == 1
        assert list(field.obj.AP.N.Matrix) == [0, 1, -1, 0, 0, 0]


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'text, size, y',
    [
        ('AB', 16.66, 3.336),  # As high as the field, which is 20pt
        ('A' * 20, 8.84, 6.464),  # As wide as the field: 118 / (20 * 0.667)
        ('A' * 99, 4, 8.4),  # Not smaller than this
    ],
)
def test_single_line_auto_size(conversion_mode, text, size, y):
    with _make_text_field_pdf(
        None, combed=False, conversion_mode=conversion_mode, da='/Helv 0 Tf 0 g'
    ) as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = text
        assert _text_positions(field.obj.AP.N) == [(1, y, size, text.encode())]


@pytest.mark.parametrize('da', ['/Helv 0 Tf 0 g', '/Nope 0 Tf 0 g', '0 g'])
def test_single_line_without_known_widths(da):
    # QPDF fills these fields, and without the widths its layout stays as it is
    results = []
    for generator in (
        DefaultAppearanceStreamGenerator,
        ExtendedAppearanceStreamGenerator,
    ):
        with _make_text_field_pdf(
            None, combed=False, conversion_mode='implicit', da=da
        ) as pdf:
            pdf.Root.AcroForm.Q = 1
            field = Form(pdf, generator)['parent.code']
            field.value = 'xyz'
            results.append(field.obj.AP.N.read_bytes())
    assert results[0] == results[1]


def test_combo_box_alignment():
    with _make_text_field_pdf(None, combed=False, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.Q = 2
        parent = pdf.Root.AcroForm.Fields[0]
        parent.FT = Name.Ch
        parent.Ff = int(FormFieldFlag.ch_combo)
        parent.Kids[0].Opt = Array([String('AB'), String('CD')])
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'AB'
        assert _text_positions(field.obj.AP.N) == [(102.992, 5.2, 12, b'AB')]


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize('quadding', [1, 2])
def test_multiline_alignment(conversion_mode, quadding):
    with _make_multiline_text_field_pdf(20, conversion_mode=conversion_mode) as pdf:
        pdf.Root.AcroForm.Q = quadding
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.value = 'AA AA\n\nA'
        two, one = (round((20 - width) * quadding / 2, 3) for width in (13.34, 6.67))
        assert _text_positions(field.obj.AP.N) == [
            (two, 52.82, 10, b'AA'),
            (two, 42.82, 10, b'AA'),
            (one, 22.82, 10, b'A'),
        ]


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
def test_multiline_text_keeps_the_rest_of_the_appearance(conversion_mode):
    with _make_multiline_text_field_pdf(120, conversion_mode=conversion_mode) as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        appearance = field.obj.AP.N
        appearance.write(
            b'1 g 0 0 120 60 re f\n' + appearance.read_bytes() + b'0 0 m S\n'
        )
        appearance.Resources.ExtGState = Dictionary(GS0=Dictionary(ca=1))
        appearance.BBox = Array([0, 0, 119.8, 60])  # LibreOffice rounds like this
        for value in 'B', 'C':
            field.value = value
        appearance = field.obj.AP.N
        content = appearance.read_bytes()
        assert content.startswith(b'q\n1 g\n0 0 120 60 re\nf\nQ\n/Tx BMC')
        assert content.endswith(b'EMC\n0 0 m\nS\n')
        assert _lines_drawn(appearance) == [b'C']
        assert Name.ExtGState in appearance.Resources
        assert Name.Helv in appearance.Resources.Font


def test_multiline_text_closes_off_what_is_left_open_before_it():
    with _make_multiline_text_field_pdf(120, conversion_mode='implicit') as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        # A white fill colour stays set, between two groups that are closed
        field.obj.AP.N.write(b'q Q 1 g 0 0 120 60 re f q Q /Tx BMC EMC')
        field.value = 'B'
        once = field.obj.AP.N.read_bytes()
        assert once.startswith(b'q\nq\nQ\n1 g\n0 0 120 60 re\nf\nq\nQ\nQ\n/Tx BMC')
        field.value = 'B'
        assert field.obj.AP.N.read_bytes() == once  # Not closed off a second time


def test_combed_text_keeps_the_dividers(va210966):
    field = Form(va210966, ExtendedAppearanceStreamGenerator)[
        'F[0].Page_1[0].DOB_Year[0]'
    ]
    old = pikepdf.unparse_content_stream(pikepdf.parse_content_stream(field.obj.AP.N))
    assert old.count(b' l\n') == 3  # Between the four cells, with no /Tx marks
    for value in '1979', '1980':
        field.value = value
    content = field.obj.AP.N.read_bytes()
    assert content.startswith(b'q\n' + old + b'\nQ\n/Tx BMC')
    assert content.count(b'/Tx BMC') == 1
    assert b'(8)' in content
    assert b'(7)' not in content


@pytest.mark.parametrize(
    'content, bbox',
    [
        # Text without /Tx marks may be the old value
        (b'0 0 120 60 re S BT /Helv 10 Tf (A) Tj ET', [0, 0, 120, 60]),
        # So may an image
        (b'0 0 120 60 re S BI /W 1 /H 1 /BPC 8 /CS /G ID x EI', [0, 0, 120, 60]),
        # The new text would be inside a text object that is still open
        (b'0 0 120 60 re S BT /Tx BMC (A) Tj EMC ET', [0, 0, 120, 60]),
        # Drawn for another box than the new text is laid out in
        (b'0 0 240 120 re S', [0, 0, 240, 120]),
    ],
)
def test_multiline_text_replaces_an_appearance_it_cannot_keep(content, bbox):
    with _make_multiline_text_field_pdf(120, conversion_mode='implicit') as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['body']
        field.obj.AP.N.write(content)
        field.obj.AP.N.BBox = bbox
        field.value = 'B'
        assert field.obj.AP.N.read_bytes().startswith(b'/Tx BMC')
        assert _lines_drawn(field.obj.AP.N) == [b'B']


def test_multiline_auto_size_shrinks_to_fit():
    with _make_text_field_pdf(
        None,
        combed=False,
        conversion_mode='implicit',
        multiline=True,
        da='/Helv 0 Tf 0 g',
    ) as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'AB\nAB\nAB'
        lines = _text_positions(field.obj.AP.N)
        assert [size for _, _, size, _ in lines] == [6.5] * 3
        # The descenders of the last line are inside the field
        assert lines[-1][1] - 0.207 * 6.5 >= 0


@pytest.mark.parametrize('quadding, empty', [(0, 0), (1, 2), (2, 5)])
def test_combed_alignment(quadding, empty):
    with _make_text_field_pdf(8, combed=True, conversion_mode='implicit') as pdf:
        pdf.Root.AcroForm.Q = quadding
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'ABC'
        [inst] = pikepdf.parse_content_stream(field.obj.AP.N, 'TJ')
        # The cells are 15pt, or 1250 units at 12pt, and an A is 667 units wide
        assert inst.operands[0][0] == Decimal('-291.5') - empty * 1250


@pytest.mark.parametrize('max_length, size', [(4, 16.66), (12, 14.99)])
def test_combed_auto_size(max_length, size):
    # Limited by the height of the field, or by the width of its cells
    with _make_text_field_pdf(
        max_length, combed=True, conversion_mode='implicit', da='/Helv 0 Tf 0 g'
    ) as pdf:
        field = Form(pdf, ExtendedAppearanceStreamGenerator)['parent.code']
        field.value = 'AB'
        sizes = pikepdf.parse_content_stream(field.obj.AP.N, 'Tf')
        assert float(sizes[-1].operands[1]) == size


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize('zero', ['0', '0.0', '.0', '0.00', '0 ', '00'])
def test_multiline_auto_size_reads_zero_as_a_number_not_a_spelling(
    conversion_mode, zero
):
    # A zero font size in the /DA means auto-size (12.7.4.3), which the extended
    # generator stands 11pt in for. The substitution used to be made by replacing
    # b'0 Tf' in the DA's bytes, and zero has more than one spelling: '0.0', '.0' and
    # '0.00' came out as 0.11, .11 and 0.011, and '0  Tf' matched nothing and kept the
    # zero, so the text was drawn at a fraction of the size its own layout had been
    # measured for, or left for the viewer to size. '0' and '00' did get 11pt, but
    # every spelling had its DA rewritten in the stream, which is checked below.
    with _make_text_field_pdf(
        None,
        combed=False,
        conversion_mode=conversion_mode,
        multiline=True,
        da=f'/Helv {zero} Tf 0 g',
    ) as pdf:
        form = Form(pdf, ExtendedAppearanceStreamGenerator)
        field = form['parent.code']
        field.value = 'AB AB'

        appearance = field.obj.AP.N
        sizes = [
            Decimal(pikepdf.unbox(inst.operands[1]))
            for inst in pikepdf.parse_content_stream(appearance, 'Tf')
        ]
        # -- the last Tf is the one in effect when the text is shown --
        assert sizes[-1] == 11
        # -- and the file's own default appearance is carried through untouched --
        assert field.default_appearance in appearance.read_bytes()


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize('value', ['', 'ABCDE'], ids=['empty', 'truncated'])
def test_combed_text_zero_max_length(text_appearance_generator, conversion_mode, value):
    with _make_text_field_pdf(0, combed=True, conversion_mode=conversion_mode) as pdf:
        form = Form(pdf, text_appearance_generator)
        field = form['parent.code']
        assert type(field.max_length) is int
        assert field.max_length == 0

        field.value = value
        assert field.value == ''
        assert form.needs_appearances is (text_appearance_generator is None)
        if text_appearance_generator is DefaultAppearanceStreamGenerator:
            assert b'() Tj' in field.obj.AP.N.read_bytes()
        elif text_appearance_generator is ExtendedAppearanceStreamGenerator:
            assert not pikepdf.parse_content_stream(field.obj.AP.N, 'Tj TJ')


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'max_length, error, message',
    [
        pytest.param(None, ValueError, 'require /MaxLen', id='missing'),
        pytest.param(Name.Oops, TypeError, '/MaxLen must be an integer', id='name'),
        pytest.param(True, TypeError, '/MaxLen must be an integer', id='boolean'),
        pytest.param(-1, ValueError, 'nonnegative', id='negative'),
    ],
)
def test_combed_text_rejects_invalid_max_length(
    text_appearance_generator, conversion_mode, max_length, error, message
):
    with _make_text_field_pdf(
        max_length, combed=True, conversion_mode=conversion_mode
    ) as pdf:
        form = Form(pdf, text_appearance_generator, ignore_max_length=True)
        field = form['parent.code']
        annotation = field.obj
        old_value = annotation.V.unparse()
        old_appearance = annotation.AP.N
        old_contents = old_appearance.read_bytes()

        if max_length is None:
            assert field.max_length is None
        else:
            with pytest.raises(error, match=message):
                _ = field.max_length
        if text_appearance_generator is not ExtendedAppearanceStreamGenerator:
            # /MaxLen is ignored and only the extended generator needs it.
            field.value = 'ABCDE'
            assert field.value == 'ABCDE'
            return
        with pytest.raises(error, match=message):
            field.value = 'ABCDE'
        raw_field = pdf.acroform.get_fields_with_qualified_name('parent.code')[0]
        with pytest.raises(error, match=message):
            form.generate_appearances.generate_text(raw_field)

        assert annotation.V.unparse() == old_value
        assert annotation.AP.N.is_same_object_as(old_appearance)
        assert annotation.AP.N.read_bytes() == old_contents
        assert not form.needs_appearances
        assert pdf.Root.AcroForm.get_raw(Name.NeedAppearances).unparse() == b'false'


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
@pytest.mark.parametrize(
    'max_length, expected', [(Decimal('3.0'), 3), (Decimal('2.5'), 2)]
)
def test_text_real_max_length_read_as_int(conversion_mode, max_length, expected):
    with _make_text_field_pdf(
        max_length, combed=False, conversion_mode=conversion_mode
    ) as pdf:
        field = Form(pdf)['parent.code']
        assert type(field.max_length) is int
        assert field.max_length == expected
        field.value = 'ABCDE'
        assert field.value == 'ABCDE'[:expected]
        # Reading does not rewrite the real /MaxLen
        assert as_decimal(field.obj.Parent.get_raw(Name.MaxLen)) == max_length


@pytest.mark.parametrize('max_length', [-1, Name.Oops])
def test_noncombed_text_malformed_max_length(max_length):
    with _make_text_field_pdf(
        max_length, combed=False, conversion_mode='implicit'
    ) as pdf:
        with pytest.raises((TypeError, ValueError)):
            Form(pdf)['parent.code'].value = 'ABCDE'
        field = Form(pdf, ignore_max_length=True)['parent.code']
        field.value = 'ABCDE'
        assert field.value == 'ABCDE'


@pytest.mark.parametrize('generator', [None, DefaultAppearanceStreamGenerator])
def test_combed_text_missing_max_length_fills_without_extended(generator):
    with _make_text_field_pdf(None, combed=True, conversion_mode='implicit') as pdf:
        field = Form(pdf, generator)['parent.code']
        field.value = 'ABCDE'
        assert field.value == 'ABCDE'


def test_extended_combed_layout_stops_at_max_length():
    with _make_text_field_pdf(4, combed=True, conversion_mode='implicit') as pdf:
        form = Form(pdf, ExtendedAppearanceStreamGenerator, ignore_max_length=True)
        field = form['parent.code']
        field.value = 'ABCDE'
        assert field.value == 'ABCDE'
        stream = field.obj.AP.N.read_bytes()
        assert b'(D)' in stream
        assert b'(E)' not in stream


@pytest.mark.parametrize('max_length, expected', [(None, 'ABCDE'), (0, '')])
def test_noncombed_text_allows_missing_and_zero_max_length(max_length, expected):
    with _make_text_field_pdf(
        max_length, combed=False, conversion_mode='implicit'
    ) as pdf:
        field = Form(pdf)['parent.code']
        assert field.max_length == max_length
        field.value = 'ABCDE'
        assert field.value == expected


@pytest.mark.parametrize('conversion_mode', ['implicit', 'explicit'])
def test_combed_text_inherits_max_length_through_direct_parents(conversion_mode):
    # /Kids holds indirect references (ISO 32000-2, Table 226), so no
    # conforming file links fields through direct dictionaries. Build a
    # conforming form, then splice direct links between the field and its
    # parent to exercise pikepdf's own /MaxLen walk.
    with _make_text_field_pdf(4, combed=True, conversion_mode=conversion_mode) as pdf:
        field = Form(pdf)['parent.code']
        ancestor = field.obj.Parent
        field.obj.Parent = Dictionary(Parent=Dictionary(Parent=ancestor))

        assert field.is_combed
        assert not field.obj.Parent.is_indirect
        assert not field.obj.Parent.Parent.is_indirect
        assert field.max_length == 4
        field.value = 'ABCDE'
        assert field.value == 'ABCD'


@pytest.mark.timeout(10, method='thread')
@pytest.mark.parametrize('parent_kind', ['direct', 'mixed', 'indirect'])
def test_text_max_length_parent_cycle(parent_kind):
    with _make_text_field_pdf(None, combed=False, conversion_mode='implicit') as pdf:
        field = Form(pdf)['parent.code']
        first = Dictionary()
        second = Dictionary()
        if parent_kind != 'direct':
            first = pdf.make_indirect(first)
        if parent_kind == 'indirect':
            second = pdf.make_indirect(second)

        field.obj.Parent = first
        first.Parent = second
        second.Parent = first
        try:
            assert field.max_length is None
        finally:
            del second.Parent


@pytest.mark.parametrize(
    'mode', [pikepdf.implicit_conversion, pikepdf.explicit_conversion]
)
@pytest.mark.parametrize('paired', [False, True])
def test_choice_inherited_options(mode, paired):
    with mode(), Pdf.new() as pdf:
        page = pdf.add_blank_page()
        options = (
            [['Red', 'Red label'], ['Blue', 'Blue label']]
            if paired
            else ['Red', 'Blue']
        )
        parent = pdf.make_indirect(Dictionary(FT=Name.Ch, T='Parent', Opt=options))
        child = pdf.make_indirect(
            Dictionary(
                T='Child', Parent=parent, Subtype=Name.Widget, Rect=[0, 0, 100, 20]
            )
        )
        parent.Kids = Array([child])
        page.Annots = Array([child])
        pdf.Root.AcroForm = Dictionary(Fields=[parent])
        field = Form(pdf)['Parent.Child']
        assert [str(option.export_value) for option in field.options] == ['Red', 'Blue']
        field.value = 'Red'
        assert field.selected.is_preset
        assert field.selected.display_value == ('Red label' if paired else 'Red')
        field.options[1].select()
        assert field.value == 'Blue'
        with pytest.raises(ValueError, match='Not a valid option'):
            field.value = 'Green'
        for local_options in (Array([]), String('malformed')):
            child.Opt = local_options
            assert field.options == ()
            with pytest.raises(ValueError, match='Not a valid option'):
                field.value = 'Red'
