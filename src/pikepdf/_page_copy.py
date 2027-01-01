# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0
"""Results and helpers for copying pages between PDFs."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import islice
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pikepdf import AcroForm, NameTree, Page, Pdf

from pikepdf._core import _action_chain
from pikepdf._layer_copy import migrate_layers
from pikepdf._named_dests import (
    DestKind,
    lookup_named_destination_entry,
    resolve_named_destination,
)
from pikepdf._outline_copy import migrate_outlines
from pikepdf.models.actions import Action, GoToAction
from pikepdf.objects import Array, Dictionary, Name, Object, String


@dataclass
class _DestRef:
    """A named-destination reference found on a copied page.

    ``owner[key]`` is the ``String``/``Name`` value to rewrite if the
    destination is renamed during migration.
    """

    owner: Dictionary
    key: Name
    kind: DestKind  # 'string' (Names.Dests name tree) or 'name' (Root.Dests dict)
    name: str  # str(value): the string text, or a name like '/Chapter1'


def _maybe_add_dest(owner: Dictionary, key: Name, refs: list[_DestRef]) -> None:
    val = owner.get(key)
    if isinstance(val, String):
        refs.append(_DestRef(owner, key, 'string', str(val)))
    elif isinstance(val, Name):
        refs.append(_DestRef(owner, key, 'name', str(val)))
    # Array values are explicit destinations and need no migration.


def _collect_from_action(action: object, refs: list[_DestRef]) -> None:
    if not isinstance(action, Dictionary):
        return
    for node in _action_chain(action):
        if isinstance(Action.from_dictionary(node), GoToAction):
            _maybe_add_dest(node, Name.D, refs)


def _collect_named_dest_refs(page_obj: Dictionary) -> list[_DestRef]:
    refs: list[_DestRef] = []
    annots = page_obj.get(Name.Annots)
    if not isinstance(annots, Array):
        return refs
    for annot in annots:
        if not isinstance(annot, Dictionary):
            continue
        _maybe_add_dest(annot, Name.Dest, refs)
        _collect_from_action(annot.get(Name.A), refs)
        aa = annot.get(Name.AA)
        if isinstance(aa, Dictionary):
            for k in aa.keys():
                _collect_from_action(aa[k], refs)
    return refs


@dataclass
class PageCopyResult:
    """Facts about a :meth:`pikepdf.Pdf.add_pages_from` operation."""

    pages_added: int
    forms: Literal['preserve', 'strip']
    fields_added: int = 0
    renamed_fields: dict[str, str] = field(default_factory=dict)
    partial_fields: list[str] = field(default_factory=list)
    named_dests_added: int = 0
    renamed_dests: dict[str, str] = field(default_factory=dict)
    dropped_dests: list[str] = field(default_factory=list)
    layers: Literal['preserve', 'ignore'] = 'preserve'
    layers_added: int = 0
    outlines: Literal['preserve', 'ignore'] = 'preserve'
    outline_items_added: int = 0
    outline_items_dropped: int = 0


def _lookup_source_entry(src: Pdf, ref: _DestRef) -> object | None:
    # Limitation: ref.name is matched as a UTF-8 string; a destination whose
    # PDF name is a non-UTF-8 byte string will not match and will be dropped.
    return lookup_named_destination_entry(src, ref.name, ref.kind)


def _resolve_source_dest(src: Pdf, ref: _DestRef) -> tuple[Object, list[Object]] | None:
    """Return (page_ref, view_params) for a named dest, or None if unresolvable."""
    arr = resolve_named_destination(src, ref.name, ref.kind)
    if arr is None:
        return None
    return arr[0], [arr[i] for i in range(1, len(arr))]


def _ensure_string_dests(dest: Pdf) -> NameTree:
    from pikepdf import NameTree

    names = dest.Root.get(Name.Names)
    if not isinstance(names, Dictionary):
        names = dest.make_indirect(Dictionary())
        dest.Root.Names = names
    if Name.Dests not in names:
        names.Dests = NameTree.new(dest).obj
    return NameTree(names.Dests)


def _ensure_name_dests(dest: Pdf) -> Dictionary:
    dd = dest.Root.get(Name.Dests)
    if not isinstance(dd, Dictionary):
        dd = dest.make_indirect(Dictionary())
        dest.Root.Dests = dd
    return dd


def _unique_string_name(nt: NameTree, name: str) -> str:
    if name not in nt:
        return name
    i = 1
    while f'{name}.{i}' in nt:
        i += 1
    return f'{name}.{i}'


def _unique_name_name(dd: Dictionary, name: str) -> str:
    if Name(name) not in dd:
        return name
    i = 1
    while Name(f'{name}.{i}') in dd:
        i += 1
    return f'{name}.{i}'


def _insert_dest(dest: Pdf, kind: str, name: str, new_arr: Array) -> str:
    entry = dest.make_indirect(Dictionary(D=new_arr))
    if kind == 'string':
        nt = _ensure_string_dests(dest)
        final = _unique_string_name(nt, name)
        nt[final] = entry
        return final
    dd = _ensure_name_dests(dest)
    final = _unique_name_name(dd, name)
    dd[Name(final)] = entry
    return final


def _rewrite_ref(ref: _DestRef, final: str) -> None:
    ref.owner[ref.key] = String(final) if ref.kind == 'string' else Name(final)


def _migrate_named_destinations(
    dest: Pdf,
    src: Pdf,
    refs: list[_DestRef],
    page_map: dict[tuple[int, int], Object],
) -> tuple[int, dict[str, str], list[str]]:
    added = 0
    renamed: dict[str, str] = {}
    dropped: list[str] = []
    decided: dict[tuple[str, str], str | None] = {}

    for ref in refs:
        dkey = (ref.kind, ref.name)
        if dkey in decided:
            final = decided[dkey]
            if final is not None and final != ref.name:
                _rewrite_ref(ref, final)
            continue
        resolved = _resolve_source_dest(src, ref)
        page_ref = resolved[0] if resolved else None
        dest_page = page_map.get(page_ref.objgen) if page_ref is not None else None
        if dest_page is None:
            decided[dkey] = None
            if ref.name not in dropped:
                dropped.append(ref.name)
            continue
        # resolved is not None here, or dest_page would be None
        new_arr = Array([dest_page, *resolved[1]])  # type: ignore[index]
        final = _insert_dest(dest, ref.kind, ref.name, new_arr)
        decided[dkey] = final
        added += 1
        if final != ref.name:
            renamed[ref.name] = final
            _rewrite_ref(ref, final)

    return added, renamed, dropped


def _resolve_indices(
    src: Pdf, pages: Iterable[int] | range | slice | None
) -> list[int]:
    n = len(src.pages)
    if pages is None:
        return list(range(n))
    if isinstance(pages, slice):
        return list(range(*pages.indices(n)))
    indices = [i if i >= 0 else n + i for i in pages]
    # src.pages[] would count an index that is still negative from the end again
    if any(i < 0 for i in indices):
        raise IndexError('Accessing nonexistent PDF page number')
    return indices


def _copy_annotations(
    dest_acro: AcroForm,
    new_pages: list[Page],
    src: Pdf,
    src_acro: AcroForm,
    src_pages: list[Page],
) -> None:
    """Give the copied pages their own annotations, and add their form fields.

    ``AcroForm.fix_copied_annotations`` does this for a single page. A field can
    have widgets on several pages, and the fields of several pages often share an
    ancestor, so going page by page adds the same field tree again for each page
    and renames it. Here the annotations of all pages are copied together. If a
    page is copied more than once, each copy still gets separate fields.
    """
    rounds: list[list[tuple[Page, list[Object]]]] = []
    times_copied: dict[tuple[int, int], int] = {}
    for new_page, src_page in zip(new_pages, src_pages, strict=True):
        if Name.Annots not in src_page.obj:
            continue
        src_annots = src_page.obj.Annots
        annots: list[Object] = []
        if isinstance(src_annots, Array):
            # transform_annotations ignores entries that are not dictionaries
            annots = [a for a in src_annots if isinstance(a, Dictionary)]
        if not annots:
            del new_page.obj.Annots
            continue
        ids = [a.objgen for a in annots if a.is_indirect]
        nth_copy = max((times_copied.get(i, 0) for i in ids), default=0)
        times_copied.update(dict.fromkeys(ids, nth_copy + 1))
        if nth_copy == len(rounds):
            rounds.append([])
        rounds[nth_copy].append((new_page, annots))

    for pages in rounds:
        new_annots, new_fields, _ = dest_acro.transform_annotations(
            Array([annot for _, annots in pages for annot in annots]),
            from_qpdf=src,
            from_acroform=src_acro,
        )
        copies = iter(new_annots)
        for new_page, annots in pages:
            page_annots = list(islice(copies, len(annots)))
            for annot in page_annots:
                if Name.P in annot:
                    annot.P = new_page.obj
            new_page.obj.Annots = Array(page_annots)
        dest_acro.add_and_rename_fields(new_fields)  # type: ignore[arg-type]  # takes the objects, not AcroFormField


def copy_pages(
    dest: Pdf,
    src: Pdf,
    pages: Iterable[int] | range | slice | None = None,
    *,
    forms: Literal['preserve', 'strip'] = 'preserve',
    layers: Literal['preserve', 'ignore'] = 'preserve',
    outlines: Literal['preserve', 'ignore'] = 'preserve',
) -> PageCopyResult:
    if layers not in ('preserve', 'ignore'):
        raise ValueError(f"layers must be 'preserve' or 'ignore', not {layers!r}")
    if outlines not in ('preserve', 'ignore'):
        raise ValueError(f"outlines must be 'preserve' or 'ignore', not {outlines!r}")
    indices = _resolve_indices(src, pages)
    src_acro = src.acroform
    dest_acro = dest.acroform

    start = len(dest.pages)
    src_pages = [src.pages[i] for i in indices]
    # Copy each page with append() (does NOT emit PageCopyWarning, unlike extend)
    for sp in src_pages:
        dest.pages.append(sp)

    if forms == 'strip':
        for offset in range(len(src_pages)):
            page_obj = dest.pages[start + offset].obj
            if Name.Annots in page_obj:
                kept = Array(
                    [a for a in page_obj.Annots if a.get(Name.Subtype) != Name.Widget]
                )
                if len(kept) == 0:
                    del page_obj.Annots
                else:
                    page_obj.Annots = kept

    renamed: dict[str, str] = {}
    if forms == 'preserve' and src_acro.exists:
        before = len(dest_acro.fields)
        new_pages = [dest.pages[start + i] for i in range(len(src_pages))]
        _copy_annotations(dest_acro, new_pages, src, src_acro, src_pages)
        for new_page, sp in zip(new_pages, src_pages, strict=True):
            src_names = [
                f.fully_qualified_name for f in src_acro.get_form_fields_for_page(sp)
            ]
            dest_names = [
                f.fully_qualified_name
                for f in dest_acro.get_form_fields_for_page(new_page)
            ]
            for old, new in zip(src_names, dest_names, strict=False):
                if old is not None and new is not None and old != new:
                    renamed[old] = new
        fields_added = len(dest_acro.fields) - before
    else:
        fields_added = 0

    partial: list[str] = []
    if forms == 'preserve' and src_acro.exists and len(indices) < len(src.pages):
        selected = set(indices)
        # Map FQN -> set of all page indices where that field has widget annotations.
        # We use get_field_for_annotation so that multi-widget fields (parent+Kids)
        # are correctly attributed to their logical FQN.
        fqn_pages: dict[str, set[int]] = {}
        for i, p in enumerate(src.pages):
            for annot in src_acro.get_widget_annotations_for_page(p):
                fld = src_acro.get_field_for_annotation(annot).top_level_field
                name = fld.fully_qualified_name
                if name is not None:
                    fqn_pages.setdefault(name, set()).add(i)
        # Collect FQNs of fields on selected pages, then filter to those that also
        # have widgets on non-selected pages.
        selected_fqns: set[str] = set()
        for sp in src_pages:
            for fld in src_acro.get_form_fields_for_page(sp):
                if fld.fully_qualified_name is not None:
                    selected_fqns.add(fld.fully_qualified_name)
        for name in selected_fqns:
            if fqn_pages.get(name, set()) - selected:
                partial.append(name)

    # Named destinations and outlines should both reach the first copy of
    # a repeated page. Collect links from every copy, including later ones.
    page_map: dict[tuple[int, int], Object] = {}
    refs: list[_DestRef] = []
    for offset, sp in enumerate(src_pages):
        page_obj = dest.pages[start + offset].obj
        page_map.setdefault(sp.obj.objgen, page_obj)
        refs.extend(_collect_named_dest_refs(page_obj))

    named_added, renamed_dests, dropped_dests = _migrate_named_destinations(
        dest, src, refs, page_map
    )

    layers_added = migrate_layers(dest, src, src_pages) if layers == 'preserve' else 0

    outline_items_added = outline_items_dropped = 0
    if outlines == 'preserve':
        outline_items_added, outline_items_dropped = migrate_outlines(
            dest, src, page_map
        )

    return PageCopyResult(
        pages_added=len(src_pages),
        forms=forms,
        fields_added=fields_added,
        renamed_fields=renamed,
        partial_fields=partial,
        named_dests_added=named_added,
        renamed_dests=renamed_dests,
        dropped_dests=dropped_dests,
        layers=layers,
        layers_added=layers_added,
        outlines=outlines,
        outline_items_added=outline_items_added,
        outline_items_dropped=outline_items_dropped,
    )
