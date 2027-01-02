# SPDX-FileCopyrightText: 2025 Dominick Johnson
# SPDX-License-Identifier: MPL-2.0

"""Support for working with interactive forms."""

from __future__ import annotations

import functools
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal
from itertools import accumulate
from typing import Any, TypeVar, cast

from pikepdf import (
    AcroForm,
    AcroFormField,
    Annotation,
    Array,
    ContentStreamInstruction,
    Dictionary,
    FormFieldFlag,
    Matrix,
    Name,
    Object,
    ObjectSet,
    Operator,
    Page,
    Pdf,
    PikepdfError,
    Rectangle,
    Stream,
    String,
    as_decimal,
    as_int,
    parse_content_stream,
    unparse_content_stream,
)
from pikepdf._core import _OwnerLock, unbox
from pikepdf.canvas import ContentStreamBuilder, SimpleFont

log = logging.getLogger(__name__)


class MultipleFieldProxy(list['_FieldWrapper']):
    """A list of fields that share the same name.

    Behaves like a list, allowing access to all duplicate fields.
    Also behaves like the first field in the list, proxying attribute access,
    to maintain backward compatibility with code expecting a single field.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(self[0], name)

    def __setattr__(self, name: str, value: object) -> None:
        # If the attribute exists on the first field, proxy the write to it
        if len(self) > 0 and hasattr(self[0], name):
            setattr(self[0], name, value)
        else:
            # Otherwise set it on the list object (e.g. internal python stuff)
            super().__setattr__(name, value)

    def __repr__(self) -> str:
        return f"<MultipleFieldProxy: {super().__repr__()}>"


class Form:
    """Utility class to make it easier to work with interactive forms.

    This is easier to use than the core {class}`pikepdf.AcroForm` implementation, but is
    higher-level, and abstracts over details in ways which do impose some limitations,
    such as failing for PDFs which have multiple fields with the same name.

    A non-exhaustive list of limitations:

    * No support for signatures
    * No support for password fields
    * No support for rich text fields
    * Multiselect choice fields are treated as single-select
    * Generating appearance streams imposes additional limitations (see
      {class}`pikepdf.form.DefaultAppearanceStreamGenerator` and
      {class}`pikepdf.form.ExtendedAppearanceStreamGenerator` for details.)
    """

    generate_appearances: AppearanceStreamGenerator | None = None
    """If provided, this object will be used to generate appearance streams for fields
    as the form is filled. If not, the `needs_appearances` flag will be set on the form.
    """
    ignore_max_length: bool
    """If True, we will ignore the MaxLen property of any text fields in this form. This
    produces a PDF that would typically not be possible to create in an interactive PDF
    reader, but this may be desirable or useful if the PDF is intended to be read by
    another automated system rather than a human.
    """
    _pdf: Pdf
    _acroform: AcroForm
    _cache: dict[str, _FieldWrapper | MultipleFieldProxy]

    def __init__(
        self,
        pdf: Pdf,
        generate_appearances: type[AppearanceStreamGenerator] | None = None,
        *,
        ignore_max_length: bool = False,
    ) -> None:
        """Initialize the form."""
        self._pdf = pdf
        self._acroform = pdf.acroform
        self._cache = {}
        if generate_appearances is not None:
            self.generate_appearances = generate_appearances(self._pdf, self._acroform)
        self.ignore_max_length = ignore_max_length

    def __getattr__(self, name: str) -> Any:
        return getattr(self._acroform, name)

    def __getitem__(self, name: str) -> _FieldWrapper | MultipleFieldProxy:
        if name in self._cache:
            return self._cache[name]
        fields = self._acroform.get_fields_with_qualified_name(name)
        if not fields:
            raise KeyError(name)

        if len(fields) > 1:
            # Wrap all fields and return the proxy list
            wrapped = MultipleFieldProxy([self._wrap(f, name) for f in fields])
            self._cache[name] = wrapped
            return wrapped

        return self._wrap(fields[0], name)

    def __contains__(self, name: str) -> bool:
        try:
            self.__getitem__(name)
            return True
        except KeyError:
            return False

    def items(self) -> Generator[tuple[str, _FieldWrapper | MultipleFieldProxy]]:
        """Yield (name, field) pairs for all fields in this form."""
        seen = set()
        for field in self._acroform.fields:
            name = field.fully_qualified_name
            if name in self._cache and name not in seen:
                seen.add(name)
                yield name, self._cache[name]
            elif (
                name in self._cache
                and field.is_radio_button
                and field.parent == self._cache[name]._field
            ):
                # We already returned the parent of this radio button
                continue
            elif name in self._cache:
                continue
            elif field.is_radio_button:
                # qpdf lists each widget separately. Look up the group by name
                # to return it once (ISO 32000-2, 12.7.5.2.4).
                fields = self._acroform.get_fields_with_qualified_name(name)
                if len(fields) > 1:
                    wrapped = MultipleFieldProxy([self._wrap(f, name) for f in fields])
                    self._cache[name] = wrapped
                    seen.add(name)
                    yield name, wrapped
                else:
                    if fields:
                        field = fields[0]
                    elif Name.T not in field.obj and field.parent.is_radio_button:
                        # A copied widget can still point to its group even
                        # when the group is missing from /AcroForm/Fields.
                        field = field.parent
                    seen.add(name)
                    yield name, self._wrap(field, name)
            else:
                seen.add(name)
                yield name, self._wrap(field, name)

    def __iter__(self) -> Iterator[_FieldWrapper | MultipleFieldProxy]:
        for _name, item in self.items():
            yield item

    def _wrap(self, field: AcroFormField, name: str) -> _FieldWrapper:
        wrapped: _FieldWrapper
        if field.is_text:
            wrapped = TextField(self, field)
        elif field.is_checkbox:
            wrapped = CheckboxField(self, field)
        elif field.is_radio_button:
            wrapped = RadioButtonGroup(self, field)
        elif field.is_pushbutton:
            wrapped = PushbuttonField(self, field)
        elif field.is_choice:
            wrapped = ChoiceField(self, field)
        elif field.field_type == Name.Sig:
            wrapped = SignatureField(self, field)
        else:
            raise RuntimeError('Unknown field type')
        self._cache[name] = wrapped
        return wrapped


_F = TypeVar('_F', bound=Callable[..., Any])


def _holding_form_lock(fn: _F) -> _F:
    """Hold the lock of the field's Pdf while fn, a method of a field, runs.

    Setting a value reads the field, sets it, and may then write appearance
    streams; another thread must not see that half done.
    """

    @functools.wraps(fn)
    def wrapper(self: _FieldWrapper, *args: Any, **kwargs: Any) -> Any:
        with self._form._pdf.lock():
            return fn(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


class _FieldWrapper:
    """Base class for other field types.

    In addition to the methods and properties documented here, all fields expose the
    same properties and methods defined on `pikepdf.AcroFormField`. These are forwarded
    to the underlying field object.
    """

    def __init__(self, form: Form, field: AcroFormField) -> None:
        self._form = form
        self._field = field

    def __getattr__(self, name: str) -> Any:
        return getattr(self._field, name)

    @property
    def is_required(self) -> bool:
        """Is this a required field?"""
        return bool(self._field.flags & FormFieldFlag.required)

    @property
    def is_read_only(self) -> bool:
        """Is this a read-only field?"""
        return bool(self._field.flags & FormFieldFlag.read_only)

    @property
    def export_enabled(self) -> bool:
        """Should this field's value be included when exporting data from the PDF?"""
        return not self._field.flags & FormFieldFlag.no_export


def _text_max_length(field: AcroFormField) -> int | None:
    # A null dictionary entry is absent (ISO 32000, 7.3.7). The qpdf
    # inherited-field accessor can stop at a literal null instead.
    obj: Object | None = field.obj
    seen = ObjectSet()
    while isinstance(obj, Dictionary) and seen.add(obj):
        value = obj.get_raw(Name.MaxLen)
        if value is not None:
            break
        obj = obj.get_raw(Name.Parent)
    else:
        return None

    max_length = as_int(value)
    if max_length is None:
        # Some producers write /MaxLen as a real; read it as an integer
        # (truncated toward zero), but never write one back.
        real = as_decimal(value)
        if real is None:
            raise TypeError("/MaxLen must be an integer")
        max_length = int(real)
    if max_length < 0:
        raise ValueError("/MaxLen must be nonnegative")
    return max_length


def _require_comb_max_length(max_length: int | None) -> int:
    if max_length is None:
        raise ValueError("Combed text fields require /MaxLen")
    return max_length


class TextField(_FieldWrapper):
    """Represents an editable text field."""

    @property
    def is_multiline(self) -> bool:
        """Is this a multiline text field?

        If True, text will be wrapped and newlines will be allowed. If False, text will
        not be wrapped and newlines are stripped.
        """
        return bool(self._field.flags & FormFieldFlag.tx_multiline)

    @property
    def is_combed(self) -> bool:
        """Is this a combed text field?

        If True, the field will be split into equal-length segments, based on
        ``max_length``, containing one character each.
        """
        return bool(self._field.flags & FormFieldFlag.tx_comb)

    @property
    def is_rich_text(self) -> bool:
        """Is this a rich text field?

        Rich text functionality is not currently implemented, but this flag is presented
        for your information.
        """
        return bool(self._field.flags & FormFieldFlag.tx_rich_text)

    @property
    def is_password(self) -> bool:
        """Is this a password field?

        Password fields are not currently implemented, but this flag is presented for
        your information.
        """
        return bool(self._field.flags & FormFieldFlag.tx_password)

    @property
    def is_file_select(self) -> bool:
        """Is this a file select field?

        File select fields are not currently implemented, but this flag is presented for
        your information.
        """
        return bool(self._field.flags & FormFieldFlag.tx_file_select)

    @property
    def spell_check_enabled(self) -> bool:
        """Should spell-checking be enabled in this field?"""
        return not self._field.flags & FormFieldFlag.tx_do_not_spell_check

    @property
    def scrolling_enabled(self) -> bool:
        """Should scrolling (horizontal or vertical) be allowed in this field?"""
        return not self._field.flags & FormFieldFlag.tx_do_not_scroll

    @property
    def max_length(self) -> int | None:
        """The maximum text length, or None if no limit is specified."""
        return _text_max_length(self._field)

    @property
    def default_value(self) -> str:
        """The default (placeholder) value of the text field."""
        return self._field.default_value_as_string

    @property
    def value(self) -> str:
        """The value of the text field."""
        return self._field.value_as_string

    @value.setter
    @_holding_form_lock
    def value(self, value: str) -> None:
        # Coerce the value into something acceptable if it isn't
        if not self.is_multiline:
            # A field value separates its lines with CR, LF or CRLF, so a
            # single-line field has to drop all three.
            value = value.replace('\r', '').replace('\n', '')
        # With ignore_max_length, /MaxLen is not read, so a malformed one does
        # not block filling the field.
        max_length = None if self._form.ignore_max_length else self.max_length
        if self.is_combed and isinstance(
            self._form.generate_appearances, ExtendedAppearanceStreamGenerator
        ):
            # Only the extended generator lays out combs by /MaxLen. Check it
            # before /V changes, so a failure leaves the field as it was.
            _require_comb_max_length(_text_max_length(self._field))
        if max_length is not None and len(value) > max_length:
            value = value[:max_length]
            log.warning('Value is too long for text field and is being truncated')
        # Set the value
        self._field.set_value(value, self._form.generate_appearances is None)
        # Generate appearance streams if requested.
        if self._form.generate_appearances is not None:
            self._form.generate_appearances.generate_text(self._field)


class CheckboxField(_FieldWrapper):
    """Represents a checkbox field."""

    @property
    def _widgets(self) -> Sequence[Object]:
        """The dictionaries that carry this checkbox's appearances.

        A checkbox with one widget is usually merged with it. Otherwise, for example
        when the same box appears on several pages, the widgets are its /Kids. Kids
        with a /T are fields of their own, and a widget with an empty /Rect may have
        no appearances; neither is included.
        """
        obj = self._field.obj
        if Name.AP in obj or Name.Kids not in obj:
            return (obj,)
        return tuple(
            kid
            for kid in cast('Sequence[Object]', obj.Kids)
            if Name.T not in kid and Name.AP in kid
        )

    @property
    def states(self) -> Sequence[Name]:
        """List the possible states for this checkbox.

        Typically this will be /Off plus one additional arbitrary value representing the
        on state.
        """
        states: dict[str, None] = {}  # Ordered set
        for widget in self._widgets:
            states.update(dict.fromkeys(widget.AP.N.keys()))
        return tuple(Name(state) for state in states)

    @property
    def on_value(self) -> Name:
        """The underlying value associated with this checkbox's "on" state."""
        for state in self.states:
            if state != Name.Off:
                return state
        raise RuntimeError("Checkbox has no on state")

    @property
    def value(self) -> Name | None:
        """The actual current stored value of this checkbox."""
        return cast('Name | None', self._field.value)

    @property
    def checked(self) -> bool:
        """Is this checkbox checked?"""
        return self._field.is_checked

    @checked.setter
    @_holding_form_lock
    def checked(self, checked: bool) -> None:
        value = self.on_value if checked else Name.Off
        obj = self._field.obj
        widgets = self._widgets
        if len(widgets) == 1 and widgets[0] == obj:
            # QPDF also sets /AS when it sets /V, so no further action needed
            self._field.set_value(value)
            return
        # QPDF only updates the first widget, so set each one here. Appearance stream
        # generation is not needed for checkboxes.
        obj.V = value
        for widget in widgets:
            widget.AS = value if value in widget.AP.N else Name.Off


class RadioButtonGroup(_FieldWrapper):
    """Represents a radio button group."""

    @property
    def _widgets(self) -> Sequence[Object]:
        """The dictionaries of the individual radio buttons in this group.

        These are usually the group's /Kids. A group with one button may be merged
        with it, and then has no /Kids.
        """
        obj = self._field.obj
        if Name.Kids in obj:
            return tuple(cast('Sequence[Object]', obj.Kids))
        appearances = obj.get(Name.AP)
        if isinstance(appearances, Dictionary) and isinstance(
            appearances.get(Name.N), Dictionary
        ):
            return (obj,)
        return ()

    @property
    def can_toggle_off(self) -> bool:
        """If radio buttons in this group are allowed to be togged off."""
        return not self._field.flags & FormFieldFlag.btn_no_toggle_off

    @property
    def states(self) -> Sequence[Name]:
        """List the possible on states of all component radio buttons in this group."""
        states: set[str] = set()
        for widget in self._widgets:
            states.update(widget.AP.N.keys())
        states.discard(str(Name.Off))
        return tuple(Name(state) for state in states)

    @property
    def options(self) -> Sequence[RadioButtonOption]:
        """A list of all available options."""
        return tuple(
            RadioButtonOption(self, cast(Dictionary, widget), index)
            for index, widget in enumerate(self._widgets)
        )

    @property
    def value(self) -> Name | None:
        """The value of the currently selected option."""
        return cast('Name | None', self._field.value)

    @value.setter
    @_holding_form_lock
    def value(self, value: Name) -> None:
        if value == Name.Off and not self.can_toggle_off:
            raise ValueError('To uncheck a radio button, check another.')
        if self._field.parent is None:
            self._field.set_value(value)
            # Appearance stream generation not needed for radio buttons, and QDPF
            # already sets /AS for all children when it sets /V for the parent, so no
            # further action needed.
        else:
            # This is a workaround for https://github.com/qpdf/qpdf/issues/1449 and can
            # be removed once a fix for that issue is broadly available in QPDF. We
            # should be able to already assume we are a terminal field, because of how
            # the Form class above works, so all the checks QPDF does should be
            # unneeded.
            self._field.obj.V = value
            for widget in self._widgets:
                # Set appearance streams for the individual radio buttons
                states = set(widget.AP.N.keys())
                if value in states:
                    widget.AS = value
                elif '/AS' in widget:
                    widget.AS = Name.Off

    @property
    def selected(self) -> RadioButtonOption | None:
        """The currently selected option."""
        value = cast('Name | None', self._field.value)
        if value is None or value == Name.Off:
            return None
        for index, widget in enumerate(self._widgets):
            if value in widget.AP.N:
                return RadioButtonOption(self, cast(Dictionary, widget), index)
        log.warning('Radio button group value does not match any radio buttons')
        return None

    @selected.setter
    def selected(self, option: RadioButtonOption) -> None:
        if option._group is not self:
            raise ValueError('Option does not belong to this group')
        self.value = option.on_value


class RadioButtonOption:
    """Represents a single radio button in a radio button group."""

    _group: RadioButtonGroup
    _annot_dict: Dictionary

    def __init__(
        self, group: RadioButtonGroup, annot_dict: Dictionary, index: int
    ) -> None:
        """Create a new option for a radio button group."""
        self._group = group
        self._annot_dict = annot_dict
        self._index = index

    @property
    def states(self) -> Sequence[Name]:
        """List the possible states for this radio button.

        Typically this will be /Off plus one additional arbitrary value representing the
        on state.
        """
        return tuple(Name(key) for key in self._annot_dict.AP.N.keys())

    @property
    def on_value(self) -> Name:
        """The underlying value associated with this button's "on" state."""
        for name in self._annot_dict.AP.N.keys():
            if name != Name.Off:
                return Name(name)
        raise RuntimeError("Radio button has no on state")

    def select(self) -> None:
        """Mark this as the selected option."""
        self._group.value = self.on_value

    @property
    def checked(self) -> bool:
        """Is this is the currently selected option?"""
        return self.on_value == self._group.value

    @checked.setter
    def checked(self, value: bool) -> None:
        if value:
            self._group.value = self.on_value
        elif self.checked:
            self._group.value = Name.Off


class PushbuttonField(_FieldWrapper):
    """Represents a pushbutton field.

    Pushbuttons retain no permanent state, so this class is merely a placeholder. It
    exposes no functionality.
    """


class ChoiceField(_FieldWrapper):
    """Represents a choice field.

    Multiselect is not currently supported; multiselect fields will still only allow
    selecting a single value.
    """

    @property
    def is_multiselect(self) -> bool:
        """Is this a multiselect field?

        Multiselect fields are currently treated as single-selection fields. True
        multiselect is not yet supported, but this flag is presented for your
        information.
        """
        # True multiselect could be enabled by setting /V to an array. However, I'm not
        # sure how to generate an appropriate appearance stream for a multiselect, and
        # QPDF doesn't seem to account for multiselect fields in it's appearance stream
        # generation algorithm either. This would require more research.
        return bool(self._field.flags & FormFieldFlag.ch_multi_select)

    @property
    def is_combobox(self) -> bool:
        """Is this a combobox field? If false, this is instead a list box."""
        return bool(self._field.flags & FormFieldFlag.ch_combo)

    @property
    def allow_edit(self) -> bool:
        """Does this field include an editable text box in addition to the dropdown?

        The field must be a comboxbox; this option is not valid for list boxes.
        """
        return bool(self._field.flags & FormFieldFlag.ch_edit)

    @property
    def spell_check_enabled(self) -> bool:
        """Should spell-checking be enabled in this field?

        This is only valid for fields that allow editing.
        """
        return not self._field.flags & FormFieldFlag.ch_do_not_spell_check

    @property
    def options(self) -> Sequence[ChoiceFieldOption]:
        """A list of all available options."""
        # The implementation in QPDF is not correct, as it only includes options which
        # are strings (see https://github.com/qpdf/qpdf/issues/1433). We opt for our own
        # implementation here.
        # It is perfectly valid for the choice field to have no options, and a
        # malformed /Opt that is not an array is treated the same way.
        options = self._field.get_inheritable_field_value('/Opt')
        return tuple(
            ChoiceFieldOption(self, cast('String | Array', opt), index)
            for index, opt in enumerate(options if isinstance(options, Array) else ())
        )

    @property
    def selected(self) -> ChoiceFieldOption | None:
        """The currently selected option, or None if no option is selected."""
        for option in self.options:
            if option.export_value == self.value:
                return option
        if self.value is None:
            return None
        return ChoiceFieldOption(self, String(self.value), None)

    @selected.setter
    @_holding_form_lock
    def selected(self, option: ChoiceFieldOption) -> None:
        if option._field is not self:
            raise ValueError('Option does not belong to this field')
        # The PDF spec uses some language which makes me believe that it may still be
        # expected to use the display value as the value of V rather than the export
        # value. It isn't entirely clear to me either way. So, this may be incorrect.
        # If so, it should be as simple a matter to fix as changing `export_value` to
        # `display_value` in both the getter and the setter.
        self._field.set_value(
            option.export_value, self._form.generate_appearances is None
        )
        # Generate appearance streams if requested.
        if self._form.generate_appearances is not None:
            self._form.generate_appearances.generate_choice(self._field)
        # I'm ignoring the /I array for now, as it only is required for multiselect.

    @property
    def value(self) -> str | None:
        """The value of the currently selected option."""
        if self._field.value is not None:
            return self._field.value_as_string
        return None

    @value.setter
    @_holding_form_lock
    def value(self, value: str | None) -> None:
        if not self.allow_edit:
            # Prevent setting a value not in the option list, unless the field is
            # editable
            # As in `options`, a missing or malformed /Opt means no options.
            okay = False
            for option in self.options:
                if option.export_value == value:
                    okay = True
                    break
            if not okay:
                raise ValueError(f"Not a valid option for this choice field: {value!r}")
        # None is not accepted by set_value and raises TypeError
        self._field.set_value(value, self._form.generate_appearances is None)  # type: ignore[arg-type]
        # Generate appearance streams if requested.
        if self._form.generate_appearances is not None:
            self._form.generate_appearances.generate_choice(self._field)


class ChoiceFieldOption:
    """Represents a single option for a choice field."""

    def __init__(
        self, field: ChoiceField, opt: String | Array, index: int | None
    ) -> None:
        """Create a new option for a choice field."""
        self._field = field
        self._opt = opt
        self._index = index

    @property
    def display_value(self) -> Object:
        """The value that will be displayed on-screen to the user in a PDF reader."""
        if isinstance(self._opt, Array):
            return self._opt[1]
        else:
            return self._opt

    @property
    def export_value(self) -> Object:
        """The value that will be used when exporting data from this form."""
        if isinstance(self._opt, Array):
            return self._opt[0]
        else:
            return self._opt

    @property
    def is_hidden(self) -> bool:
        """Is this option hidden?

        Hidden options are still settable via code, but are not shown to users in PDF
        reader applications.
        """
        return self._index is not None and self._index < int(
            self._field._field.obj.get(Name.TI, 0)
        )

    @property
    def is_preset(self) -> bool:
        """Is this option one of the field's preset options?

        If false, this is a manually entered value typed by the user in an editable
        choice field.
        """
        return self._index is not None

    def select(self) -> None:
        """Set this option as the selected option."""
        self._field.selected = self

    @property
    def selected(self) -> bool:
        """Is this the currently selected option?"""
        return self._field.value == self.export_value


class SignatureField(_FieldWrapper):
    """Represents a signature field.

    Signatures are not truly supported.
    """

    def stamp_overlay(
        self,
        overlay: Object | Page,
        *,
        expand_rect: int
        | float
        | Decimal
        | Sequence[int | float | Decimal]
        | None = None,
    ) -> Name:
        """Stamp an image over the top of a signature field.

        This is *not* true support for PDF signatures. Rather, it is merely a utility
        for adding an image to the PDF at the location of a signature field.

        This uses `pikepdf.Page.add_overlay` under the hood, see that method for
        additional usage information.

        If the bounding box of the signature field is smaller than the "visual"
        signature area in the PDF, you may use the ``expand_rect`` parameter to increase
        the dimensions of the rectangle when stamping. This may be any of the
        following types:

        * A number, which will be added equally to all sides of the box
        * A sequence of two numbers, which will be added on the X and Y axis,
          respectively
        * A sequence of four numbers, which will be added to the left, bottom, right,
          and top sides respectively

        Positive numbers will increase the size of the box, and negative numbers will
        decease it.
        """
        with _OwnerLock((self._form._pdf, overlay)):
            # There is allowed to be only one annot per sig field, see 12.7.5.5
            field_annot = self._form._acroform.get_annotations_for_field(self._field)[0]
            if Name.P in field_annot.obj:
                # The annot keeps a reference to the page (not always the case)
                return Page(field_annot.obj.P).add_overlay(
                    overlay, self._expand_rect(field_annot.rect, expand_rect)
                )
            for page in self._form._pdf.pages:
                # Fall back to looping through all possible pages.
                for annot in self._form._acroform.get_widget_annotations_for_page(page):
                    if annot == field_annot:
                        return page.add_overlay(
                            overlay, self._expand_rect(annot.rect, expand_rect)
                        )
        raise ValueError("Could not find annotation for signature field")

    def _expand_rect(
        self,
        rect: Rectangle,
        expand_by: int | float | Decimal | Sequence[int | float | Decimal] | None,
    ) -> Rectangle:
        if expand_by is None:
            return rect
        expand: tuple[
            int | float | Decimal,
            int | float | Decimal,
            int | float | Decimal,
            int | float | Decimal,
        ]
        if isinstance(expand_by, (int, float, Decimal)):
            expand = (expand_by, expand_by, expand_by, expand_by)
        elif len(expand_by) == 2:
            expand = (expand_by[0], expand_by[1], expand_by[0], expand_by[1])
        else:
            expand = (expand_by[0], expand_by[1], expand_by[2], expand_by[3])
        return Rectangle(
            rect.llx - float(expand[0]),
            rect.lly - float(expand[1]),
            rect.urx + float(expand[2]),
            rect.ury + float(expand[3]),
        )


class AppearanceStreamGenerator(ABC):
    """Appearance stream generators are used to render forms.

    They are used by the `pikepdf.form.Form` class to optionally generate appearance
    streams as forms are filled.
    """

    pdf: Pdf
    form: AcroForm

    def __init__(self, pdf: Pdf, form: AcroForm) -> None:
        """Initialize the appearance stream generator."""
        self.pdf = pdf
        self.form = form

    @abstractmethod
    def generate_text(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a text field."""

    @abstractmethod
    def generate_choice(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a choice field."""


class DefaultAppearanceStreamGenerator(AppearanceStreamGenerator):
    """Basic appearance stream generator using QPDF's default algorithm.

    It is thus subject to all the same
    `limitations <https://qpdf.readthedocs.io/en/stable/cli.html#option-generate-appearances>`_.

    Briefly summarized, these limitations are:

    * Cannot generate appearance streams using encodings other than ASCII, WinAnsi, or
      MacRoman
    * No support for multiline text
    * No support for auto-sized text
    * Does not respect quadding

    Using this class will produce the same results as the following code:

    .. code-block:: python

        form = Form(pdf, generate_appearances = None)
        ...
        pdf.generate_appearances()

    However, unlike the above, appearances will be generated on the fly as the form is
    filled out, rather than all at once at the end.

    You may extend this class to customize appearance streams or add support for
    features you need.
    """

    def generate_text(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a text field."""
        for annot in self.form.get_annotations_for_field(field):
            field.generate_appearance(annot)

    def generate_choice(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a choice field."""
        for annot in self.form.get_annotations_for_field(field):
            field.generate_appearance(annot)


class ExtendedAppearanceStreamGenerator(DefaultAppearanceStreamGenerator):
    """Alternate appearance stream generator to address limitations of the default one.

    Improved features include:
      * Supports multiline text fields, with caveats:

      * Word wrap does not take scaling factors (other than font size) into account

      * Spacing operators not taken into consideration either

      * Due to limitations in Firefox's PDF viewer, the font and the line breaks will be
        incorrect when viewed in Firefox. PDFs filled by full-fat PDF readers, including
        Adobe Acrobat Reader, exhibit the same behavior when viewed in Firefox.

      * Supports combed text fields, with most of the same caveats as above

      * Respects quadding (centered and right-aligned text) in text fields and combo
        boxes

      * Fits auto-sized text into text fields and combo boxes

    Quadding and auto-sizing need a simple font whose widths are known, and are not
    applied if the default appearance of the field sets a text matrix.

    Otherwise, this implementation has most of the same limitations as the default
    implementation. Unlike the default implementation, this is implemented in Python
    rather than C++, so will also be less performant.
    """

    def generate_text(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a text field."""
        if field.flags & FormFieldFlag.tx_multiline:
            _text_appearance_multiline(self.pdf, self.form, field)
        elif field.flags & FormFieldFlag.tx_comb:
            _text_appearance_combed(self.pdf, self.form, field)
        else:
            super().generate_text(field)
            _fit_single_line(self.pdf, self.form, field)

    def generate_choice(self, field: AcroFormField) -> None:
        """Generate the appearance stream for a choice field."""
        super().generate_choice(field)
        if field.flags & FormFieldFlag.ch_combo:
            _fit_single_line(self.pdf, self.form, field)


# The following functions are used to generate appearance streams for text inputs. With
# some additional refinement, some of this functionality could be moved to the canvas
# submodule and exposed as part of a public API. Right now, however, it's probably too
# specialized; it couldn't be used to create an arbitrary text box separate from a form
# field.
#
# Generating appearance streams for text fields is not trivial. Section 12.7.4.3 of the
# PDF 2.0 spec (Variable text) lays out how this is to be done. Also refer to the
# following similar implementations for references:
#
# * https://github.com/py-pdf/pypdf/blob/5c3550f66c5da530eb8853da91afe0f942afcbef/pypdf/_writer.py#L857
# * https://github.com/mozilla/pdf.js/blob/2c87c4854a486d5cd0731b947dd622f8abe5e1b5/src/core/annotation.js#L2138
# * https://github.com/fwenzel/pdftk/blob/a3db40d1a43207eaad558aa9591ef81403b51616/java/pdftk/com/lowagie/text/pdf/AcroFields.java#L407
# * https://github.com/qpdf/qpdf/blob/81823f4032caefd1050bccb207d315839c1c48db/libqpdf/QPDFFormFieldObjectHelper.cc#L746


# The size of auto-sized text when there is nothing to measure, and its largest size in
# a multiline field
_AUTO_FONT_SIZE = Decimal(11)
# Auto-sized text does not get smaller than this, even if it does not fit
_MIN_AUTO_FONT_SIZE = Decimal(4)
# The height of a line and the distance of its text from the edges, as in QPDF
_LINE_HEIGHT = Decimal('1.2')
_LINE_MARGIN = Decimal(1)


def _fit_single_line(pdf: Pdf, form: AcroForm, field: AcroFormField) -> None:
    """Align and auto-size the single line of text that QPDF has generated.

    QPDF draws the text at the left edge, and uses 11pt for an auto-sized font.
    Everything else in its appearance stream, such as the border, is kept.
    """
    if not isinstance(field.default_resources, Dictionary):
        return
    try:
        da_info = _DaInfo.decode_for_field(field)
    except (LookupError, RuntimeError, TypeError, ValueError):
        # Unlike us, QPDF does not need to know the font
        return
    if da_info.text_matrix is not None or da_info.font_size < 0:
        return
    if field.quadding not in (1, 2) and not da_info.auto_sized:
        return
    for annot in form.get_annotations_for_field(field):
        appearances = annot.obj.get(Name.AP)
        if not isinstance(appearances, Dictionary):
            continue
        appearance = appearances.get(Name.N)
        if not isinstance(appearance, Stream):
            continue
        fitted = _fit_line_in_stream(appearance, field.quadding, da_info)
        if fitted is not None:
            entries = {
                key: value
                for key, value in appearance.stream_dict.items()
                if key not in ('/Length', '/Filter', '/DecodeParms')
            }
            appearances.N = pdf.make_stream(fitted, entries)


def _fit_line_in_stream(
    appearance: Stream, quadding: int, da_info: _DaInfo
) -> bytes | None:
    """Return the content of an appearance stream of QPDF with its line fitted."""
    bbox_array = appearance.get(Name.BBox)
    if not isinstance(bbox_array, Array):
        # QPDF has not filled it either
        return None
    bbox = Rectangle(bbox_array)
    instructions = list(parse_content_stream(appearance))
    # QPDF replaces what is between /Tx BMC and EMC
    start = next(
        (n for n, inst in enumerate(instructions) if inst.operator == Operator('BMC')),
        None,
    )
    if start is None:
        return None
    found: dict[str, int] = {}
    for n, inst in enumerate(instructions[start:], start):
        if inst.operator == Operator('EMC'):
            break
        found[str(inst.operator)] = n
    if not {'Tf', 'Td', 'Tj'} <= found.keys():
        return None
    text = bytes(cast(String, instructions[found['Tj']].operands[0]))
    # The width at a font size of 1
    unit_width = Decimal(da_info.font.text_width(text))
    if unit_width <= 0:
        return None
    width = Decimal(bbox.width) - 2 * _LINE_MARGIN
    x, y = (Decimal(unbox(n)) for n in instructions[found['Td']].operands)
    font_size = da_info.font_size
    if da_info.auto_sized:
        font_size = _limit_auto_size(
            Decimal(bbox.height) / _LINE_HEIGHT, width / unit_width
        )
        # QPDF centers the line, whose baseline is 0.4 of the font size below the middle
        y += Decimal('0.4') * (da_info.font_size - font_size)
        instructions[found['Tf']] = ContentStreamInstruction(
            [da_info.font_name, font_size], Operator('Tf')
        )
    if quadding in (1, 2):
        # Text that is too long starts at the left edge, whatever its alignment
        x += max(width - unit_width * font_size, Decimal(0)) * quadding / 2
    instructions[found['Td']] = ContentStreamInstruction([x, y], Operator('Td'))
    return unparse_content_stream(instructions)


def _limit_auto_size(*limits: Decimal) -> Decimal:
    """Return the largest auto-sized font size within limits, in steps of 0.01pt."""
    size = min(limits).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    return max(size, _MIN_AUTO_FONT_SIZE)


def _text_appearance_multiline(pdf: Pdf, form: AcroForm, field: AcroFormField) -> None:
    da_info = base_info = _DaInfo.decode_for_field(field)
    for annot in form.get_annotations_for_field(field):
        # There is likely only one annot, but we have to allow for multiple
        bbox = annot.rect.to_bbox()
        if base_info.auto_sized:
            da_info = _fit_multiline(base_info, field.value_as_string, bbox)
        with _text_stream_builder(da_info.da) as cs:
            if da_info.text_matrix is None:
                # If there is no existing matrix, create located at the upper-right of
                # the bbox (with allowance for the height of the text).
                cs.set_text_matrix(
                    Matrix.identity().translated(
                        bbox.llx, Decimal(bbox.ury) - da_info.text_ascent
                    )
                )
            _layout_multiline_text(
                cs, field.value_as_string, da_info, bbox, field.quadding
            )
        _apply_appearance_stream(pdf, annot, cs, bbox, da_info)


def _text_appearance_combed(pdf: Pdf, form: AcroForm, field: AcroFormField) -> None:
    max_length = _require_comb_max_length(_text_max_length(field))
    da_info = base_info = _DaInfo.decode_for_field(field)
    for annot in form.get_annotations_for_field(field):
        # There is likely only one annot, but we have to allow for multiple
        bbox = annot.rect.to_bbox()
        if base_info.auto_sized:
            da_info = _fit_combed(base_info, field.value_as_string, bbox, max_length)
        with _text_stream_builder(da_info.da) as cs:
            if da_info.text_matrix is None:
                # If there is no existing matrix, create located at the lower-right of
                # the bbox (with allowance for the descent of the text).
                # Fallback to zero
                bottom_offset = da_info.font.descent or 0
                # Scale to text-space
                bottom_offset = da_info.font.convert_width(
                    bottom_offset, da_info.font_size
                )
                cs.set_text_matrix(
                    Matrix.identity().translated(
                        bbox.llx, Decimal(bbox.lly) - bottom_offset
                    )
                )
            _layout_combed_text(
                cs, field.value_as_string, da_info, bbox, max_length, field.quadding
            )
        _apply_appearance_stream(pdf, annot, cs, bbox, da_info)


def _replace_variable_text(
    appearance: Object | None, bbox: Rectangle, text: bytes
) -> tuple[bytes, Dictionary] | None:
    """Put the new text into an old appearance stream, keeping what else it draws.

    As ISO 32000-1, 12.7.3.3 says, the text replaces what is between /Tx BMC and EMC, or
    follows a stream without these marks. Returns the content and a copy of the old
    resources, or None if the text has to be the whole appearance.
    """
    if not isinstance(appearance, Stream):
        return None
    head: list[Any] = []
    tail: list[Any] = []
    part, depth = head, 0
    try:
        for inst in parse_content_stream(appearance):
            operator = str(inst.operator)
            if depth:  # Inside the marks, where the old text is
                depth += {'BMC': 1, 'BDC': 1, 'EMC': -1}.get(operator, 0)
            elif operator in ('BMC', 'BDC') and Name.Tx in list(inst.operands)[:1]:
                part, depth = tail, 1
            else:
                part.append(inst)
        operators = [str(inst.operator) for inst in head]
        # How many q are open after each operator before the text
        q_open = [*accumulate({'q': 1, 'Q': -1}.get(op, 0) for op in operators)]
        closed = q_open[-1:] in ([], [0])
        if operators.count('BT') != operators.count('ET'):
            return None  # The new text would be inside a text object
        shows = {'Tj', 'TJ', "'", '"', 'Do', 'INLINE IMAGE'}
        if part is head and (not closed or shows & {*operators}):
            return None  # Without marks, this may be the old value
        # The text is laid out for an untransformed box of the size of the annotation
        box = Rectangle(cast(Array, appearance.BBox))
        off = box.llx, box.lly, box.width - bbox.width, box.height - bbox.height
        matrix = Matrix(appearance.get(Name.Matrix, Matrix()))
        if matrix != Matrix() or max(map(abs, off)) > 0.5:  # Writers round the box
            return None
        before, after = unparse_content_stream(head), unparse_content_stream(tail)
        # Copies, so that adding the font does not change a shared dictionary
        old_resources = appearance.get(Name.Resources, Dictionary())
        resources = Dictionary(dict(old_resources.as_dict()))
        old_fonts = resources.get(Name.Font, Dictionary())
        resources.Font = Dictionary(dict(old_fonts.as_dict()))
    except (AttributeError, TypeError, ValueError, PikepdfError):
        return None
    # Keep colours, transformations and clipping away from the new text, unless it is
    # all in one q ... Q group already
    if before and closed and min(q_open[:-1], default=0) < 1:
        before = b'q\n%s\nQ' % before
    return b'\n'.join((before, text.rstrip(), after)).strip() + b'\n', resources


def _apply_appearance_stream(
    pdf: Pdf,
    annot: Annotation,
    cs: ContentStreamBuilder,
    bbox: Rectangle,
    da_info: _DaInfo,
) -> None:
    """Convert content stream to a Form XObject and save in annotation.

    The appearance stream is saved in the annotation dictionary (AP) under the normal
    (N) key. What the old one draws besides the text is kept where possible.
    """
    content, resources = cs.build(), Dictionary(Font=Dictionary())
    old = annot.obj.AP.get(Name.N) if Name.AP in annot.obj else None
    if kept := _replace_variable_text(old, bbox, content):
        content, resources = kept
    resources.Font[da_info.font_name] = da_info.font.register(pdf)
    xobj = _create_form_xobject(pdf, bbox, content, resources)
    if Name.AP in annot.obj:
        annot.obj.AP.N = xobj
    else:
        annot.obj.AP = Dictionary(N=xobj)


@dataclass
class _DaInfo:
    da: bytes
    font: SimpleFont
    font_name: Name
    font_size: Decimal
    char_spacing: Decimal | None = None
    word_spacing: Decimal | None = None
    line_spacing: Decimal | None = None
    text_matrix: Matrix | None = None
    auto_sized: bool = False
    default_da: bytes = b''  # As the file has it, if da adds the size of the font

    @classmethod
    def decode_for_field(cls, field: AcroFormField) -> _DaInfo:
        """Parse the default appearance, returning it and the font styling information.

        The default appearance is a value that is used to initialize the content stream
        for text fields. It must at minimum contain a `Tf` operator, which indicates the
        font family and size.
        """
        da = field.default_appearance
        tmp_pdf = Pdf.new()
        tmp_stream = tmp_pdf.make_stream(da)
        instructions = parse_content_stream(tmp_stream)
        # Locate the last Tf operator and use its operands (In theory there should only
        # be one, but you never know...). Also locate the optional Tm operator.
        tf_op = Operator('Tf')
        tm_op = Operator('Tm')
        tf_inst = None
        tm_inst = None
        for inst in instructions:
            if inst.operator == tf_op:
                tf_inst = inst
            if inst.operator == tm_op:
                tm_inst = inst
        if tf_inst is None:
            # This state is not valid according to the spec, but for robustness we could
            # consider adding a fallback.
            raise RuntimeError(
                "No Tf operator found in default appearance stream for "
                f"{field.fully_qualified_name}"
            )
        # Load styling information from the DA
        font_family_obj, font_size_obj = tf_inst.operands
        font_family = cast(Name, font_family_obj)
        font_size: Decimal
        if font_size_obj == 0:
            # It is allowed for the font_size to be zero, which indicates an auto-sized
            # font (See 12.7.4.3). Its size depends on the text and on the bounding box,
            # so with_font_size() sets it once they are known. Until then, pretend it is
            # 11pt.
            font_size = _AUTO_FONT_SIZE
        else:
            # In explicit conversion mode the operand is a pikepdf.Integer or Real,
            # which Decimal() refuses, so unbox it to an int or Decimal first.
            font_size = Decimal(unbox(font_size_obj))
        font = SimpleFont.load(font_family, field.default_resources)
        matrix: Matrix | None = (
            cast(Matrix, tm_inst.operands[0]) if tm_inst is not None else None
        )
        # Make up a value for line spacing.
        #
        # The PDF spec gives no information about what forms should use for line spacing
        # if not defined in the DA (which is usually isn't). I've chosen to use the
        # font's default leading value if available, then fall back to using the font
        # size. Using the font size as the line spacing appears to be what Evince
        # Document Viewer is doing, so it seems like a reasonable fallback.
        #
        # Leading is in glyph space, like the rest of the font descriptor. Many
        # producers store only the gap between lines in it (33 for Arial), which would
        # draw the lines on top of each other, so the font size is also the minimum.
        #
        # We could parse the DA and see if by chance we can extract custom values
        # that may be set for spacing. (I haven't seen examples of this, but it would
        # probably be more correct.)
        info = cls(da, font, font_family, font_size, text_matrix=matrix)
        info.line_spacing = info._default_line_spacing()
        if font_size_obj == 0:
            info.auto_sized = True
            info.default_da = da
            return info.with_font_size(font_size)
        return info

    @property
    def text_ascent(self) -> Decimal:
        """The height of a line above its baseline, in text space."""
        ascent = self.font.ascent
        if ascent is None:
            # Fallback to full line height
            return self.line_spacing or Decimal(0)
        # Scale to text-space
        return Decimal(self.font.convert_width(ascent, self.font_size))

    def _default_line_spacing(self) -> Decimal:
        leading = self.font.convert_width(self.font.leading, self.font_size)
        return max(Decimal(leading), self.font_size)

    def with_font_size(self, font_size: Decimal) -> _DaInfo:
        """Return a copy for an auto-sized font, with its size set to font_size."""
        # The size is appended as an operator of its own rather than patched into the
        # DA's bytes. Zero is a number, not a spelling: `0.0`, `.0` and `0.00` are all
        # auto-sized, and replacing the literal b'0 Tf' in them yields 0.11, .11 and
        # 0.011 -- text drawn at a fraction of the size its layout is measured for. A
        # later Tf wins, so this sets the size whatever the file wrote.
        substitution = ContentStreamBuilder()
        substitution.set_text_font(self.font_name, font_size)
        info = replace(self, font_size=font_size)
        info.da = self.default_da + b'\n' + substitution.build()
        info.line_spacing = info._default_line_spacing()
        return info


@contextmanager
def _text_stream_builder(da: bytes) -> Generator[ContentStreamBuilder]:
    """Utility to build text content streams for variable text fields.

    Example:

    .. code-block:: python

        with _text_stream_builder(da) as cs:
            # Make calls against cs, e.g.:
            cs.show_text(b'some text')
            ...

        # Now cs is complete. (Make sure you are outside the context manager; additional
        # operations are added once the context manager closes.)
    """
    content_builder = ContentStreamBuilder()
    content_builder.begin_marked_content(Name.Tx)
    content_builder.push()
    # Adobe includes a re, E, and n operation here (Creating a clip rectangle). Many
    # other PDF viewers do similarly. This is probably a good idea for the future, but
    # for now, while the layout algorithm is still imperfect, there is probably value in
    # not clipping and just showing what was entered.
    content_builder.begin_text()
    content_builder.extend(da)
    yield content_builder
    content_builder.end_text()
    content_builder.pop()
    content_builder.end_marked_content()


def _encode_for_display(font: SimpleFont, text: str) -> bytes:
    """Encode text for the font, with '?' for characters it cannot encode.

    QPDF does the same when it generates the appearance of a single-line field.
    """

    def encode_char(char: str) -> bytes:
        try:
            # Empty if /Differences has no code for the character
            return font.encode(char)
        except NotImplementedError:
            # If the font uses an unsupported encoding, we will assume it is at least
            # an ASCII-compatible encoding and go for it.
            return char.encode('ascii', errors='replace')
        except UnicodeEncodeError:
            return b''

    return b''.join(encode_char(char) or encode_char('?') for char in text)


def _fit_multiline(da_info: _DaInfo, text: str, bbox: Rectangle) -> _DaInfo:
    """Shrink an auto-sized font until the wrapped text fits in the bounding box."""
    encoded_text = _encode_for_display(da_info.font, text)
    width, height = Decimal(bbox.width), Decimal(bbox.height)
    font_size = _AUTO_FONT_SIZE
    while True:
        da_info = da_info.with_font_size(font_size)
        lines = _wrap_text(encoded_text, da_info, width)
        descent = da_info.font.convert_width(da_info.font.descent or 0, font_size)
        text_height = (
            da_info.text_ascent
            + max(len(lines) - 1, 0) * (da_info.line_spacing or font_size)
            - descent
        )
        text_width = max((_line_width(line, da_info) for line in lines), default=0)
        if text_height <= height and text_width <= width:
            return da_info
        if font_size <= _MIN_AUTO_FONT_SIZE:
            return da_info
        font_size -= Decimal('0.5')


def _line_width(line: bytes, da_info: _DaInfo) -> Decimal:
    return Decimal(
        da_info.font.text_width(
            line, da_info.font_size, word_spacing=da_info.word_spacing or Decimal(0)
        )
    )


def _wrap_text(text: bytes, da_info: _DaInfo, width: Decimal) -> list[bytes]:
    """Split encoded text into lines, wrapping those that are wider than width."""
    font = da_info.font
    font_size = da_info.font_size
    # Word spacing in the PDF specification is something that is added *in addition* to
    # the width of the space, but we also want to take the width of the space itself
    # into account for what we're doing.
    word_spacing = Decimal(font.text_width(' ', font_size)) + (
        da_info.word_spacing or Decimal(0)
    )
    lines: list[bytes] = []
    for line in text.splitlines():
        line_width: Decimal = Decimal(0)
        line_words: list[bytes] = []
        for word in line.split():
            word_len = Decimal(font.text_width(word, font_size))
            # A space is drawn between two words, so the first word of a line is not
            # charged for one. Charging it measured every line a space wider than the
            # line that gets drawn, which wrapped a word that would have fit, and a
            # line with nothing on it yet wrapped to an empty line before its first
            # word. A word too long for the box still overflows to the right, as the
            # known issues of _layout_multiline_text() say it does.
            spacing = word_spacing if line_words else Decimal(0)
            if line_words and line_width + spacing + word_len > width:
                # Wrap if too long
                lines.append(b' '.join(line_words))
                line_width = word_len
                line_words = [word]
            else:
                # Append to end of current line
                line_words.append(word)
                line_width += spacing + word_len
        lines.append(b' '.join(line_words))
    return lines


def _layout_multiline_text(
    content: ContentStreamBuilder,
    text: str,
    da_info: _DaInfo,
    bbox: Rectangle,
    quadding: int,
) -> None:
    r"""Lay out the given text, wrapping at the edges of the bounding box.

    This layout algorithm is incomplete and somewhat rudimentary, but should produce
    acceptable results for most common use cases.

    Known issues:

    * Does not respect field-defined spacing.
    * The text may overflow out the bottom of the box. We don't try to prevent this
      currently, though a correct implementation would do so if scrolling was
      disabled.
    * Words which are longer than the box width may overflow out the right side.
    * Does not allow line breaks other than at ' ' or '\n' characters.
    * Only ASCII, WinAnsi, and MacRoman encodings are supported.
    """
    # Fallback to font size if line spacing not provided
    content.set_text_leading(da_info.line_spacing or da_info.font_size)
    width = Decimal(bbox.width)
    aligned = quadding in (1, 2) and da_info.text_matrix is None
    indent = Decimal(0)
    encoded_text = _encode_for_display(da_info.font, text)
    for lineno, line in enumerate(_wrap_text(encoded_text, da_info, width)):
        if lineno != 0:
            content.move_cursor_new_line()
        if not line:
            continue
        if aligned and (line_width := _line_width(line, da_info)) > 0:
            # A new line starts below the start of the one before it
            space = max(width - line_width, Decimal(0)) * quadding / 2
            content.move_cursor(space - indent, 0)
            indent = space
        content.show_text(line)


def _fit_combed(
    da_info: _DaInfo, text: str, bbox: Rectangle, max_length: int | Decimal
) -> _DaInfo:
    """Fit an auto-sized font to the cells of a comb."""
    font = da_info.font
    # The widest character, at a font size of 1
    unit_width = max(
        (
            Decimal(font.text_width(_encode_for_display(font, char)))
            for char in text[: int(max_length)]
        ),
        default=Decimal(0),
    )
    if unit_width <= 0:
        return da_info
    cell_width = Decimal(bbox.width) / max_length
    return da_info.with_font_size(
        _limit_auto_size(Decimal(bbox.height) / _LINE_HEIGHT, cell_width / unit_width)
    )


def _layout_combed_text(
    content: ContentStreamBuilder,
    text: str,
    da_info: _DaInfo,
    bbox: Rectangle,
    max_length: int | Decimal,
    quadding: int,
) -> None:
    """Lay out text, spacing characters evenly according to comb size.

    This layout algorithm is incomplete and somewhat rudimentary, but should produce
    acceptable results for most common use cases.

    Known issues:

    * Only ASCII, WinAnsi, and MacRoman encodings are supported.
    """
    if max_length == 0:
        # A zero-length field has no cells in which to draw text.
        return
    # Draw no more characters than there are cells, even when /MaxLen was
    # ignored or /V was already too long.
    text = text[: int(max_length)]
    font = da_info.font
    font_size = da_info.font_size
    width = bbox.width
    comb_size = Decimal(width) / max_length
    comb_size_gs = Decimal(font.convert_width_reverse(comb_size, font_size))
    parts: list[bytes | int | float | Decimal] = []
    # Text that is centered or right-aligned leaves the first cells empty
    empty_cells = 0
    if quadding in (1, 2) and da_info.text_matrix is None:
        empty_cells = (int(max_length) - len(text)) * quadding // 2
    last_width: Decimal = -empty_cells * comb_size_gs
    for char in text:
        encoded_char = _encode_for_display(font, char)
        space_needed = (font.unscaled_char_width(encoded_char) - comb_size_gs) / 2
        parts.append(last_width + space_needed)
        parts.append(encoded_char)
        last_width = space_needed
    content.show_text_with_kerning(*parts)


def _create_form_xobject(
    pdf: Pdf, bbox: Rectangle, content: bytes, resources: Dictionary
) -> Stream:
    """Convert a content stream into a Form XObject."""
    return pdf.make_stream(
        content,
        Type=Name.XObject,
        Subtype=Name.Form,
        FormType=1,
        BBox=bbox,
        Resources=resources,
    )
