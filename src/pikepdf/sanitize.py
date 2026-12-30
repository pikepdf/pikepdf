# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Helpers for removing potentially unwanted content from a PDF.

What is "safe" to remove from a PDF depends entirely on your use case and
threat model. The functions in this module each perform one narrowly scoped,
low-risk operation: they remove active or auxiliary content (scripts, embedded
files, actions that reach the network or filesystem, multimedia and rich-media
content, thumbnails, search indexes, Web Capture information, private
application data, and the portfolio view) while leaving the standard page
content, page geometry, and document metadata in place.

These operations are *not* guaranteed to leave a document's appearance
unchanged. PDF JavaScript, for example, can alter how a document renders, so
removing it may change the result — although in practice most PDFs are designed
to display correctly without it, since many viewers do not run PDF JavaScript.

They deliberately do **not** strip XFA, AcroForm, annotations, the document
``/ID``, or metadata wholesale, because those operations frequently destroy
legitimate document content. See the :doc:`Sanitizing PDFs </topics/sanitize>`
topic for a discussion of the tradeoffs and the limits of what programmatic
sanitization can accomplish.

Each function acts on the places where the PDF specification defines the content
it removes. None of them scans strings or streams for data that resembles a
script or executable, or looks for data in third-party extensions to PDF, except
the ``/PieceInfo`` entries that :func:`remove_private_app_data` removes.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any, TypeVar

from pikepdf._core import ObjectSet, _holders, _possible_actions
from pikepdf._explicit_conv import explicit_conversion
from pikepdf.objects import Array, Dictionary, Name, Stream

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pikepdf import Object, Pdf


_F = TypeVar('_F', bound='Callable[..., Any]')


def _holding_pdf_lock(fn: _F) -> _F:
    """Hold the lock of fn's ``pdf`` argument while fn runs.

    Each removal reads the document and then changes it in many steps, which
    another thread must not see half done. ``pdf`` is the last argument of
    each function this decorates.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        pdf = kwargs['pdf'] if 'pdf' in kwargs else args[-1]
        with pdf.lock():
            return fn(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


__all__ = [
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
]

# Action subtypes (the value of an action dictionary's /S key).
_JS_SUBTYPES = frozenset({Name.JavaScript})
_EXTERNAL_SUBTYPES = frozenset(
    {Name.URI, Name.Launch, Name.GoToR, Name.GoToE, Name.SubmitForm, Name.ImportData}
)
_MULTIMEDIA_SUBTYPES = frozenset(
    {Name.Rendition, Name.Movie, Name.Sound, Name.RichMediaExecute}
)

# Additional-actions (/AA) events that may hold only an ECMAScript action, on
# the catalog (ISO 32000-2:2020, Table 200) and on form fields (Table 199). A
# page's /C event is unrelated to a field's and may hold any action.
_CATALOG_SCRIPT_EVENTS = frozenset({Name.WC, Name.WS, Name.DS, Name.WP, Name.DP})
_FIELD_SCRIPT_EVENTS = frozenset({Name.K, Name.F, Name.V, Name.C})

# Entries that hold an action: a document's /OpenAction, the /A of annotations
# and outline items, the /NA and /PA of navigation nodes, and the /PA of a link
# annotation, which keeps a URI action that another action replaced.
_ACTION_SLOTS = (Name.OpenAction, Name.A, Name.NA, Name.PA)

# Media-bearing annotation subtypes mapped to the entries that reference their
# (possibly embedded or external) media, stripped when defanging.
_MEDIA_ANNOT_KEYS: dict[Name, tuple[Name, ...]] = {
    Name.Movie: (Name.Movie,),
    Name.Sound: (Name.Sound,),
    Name.RichMedia: (Name.RichMediaContent, Name.RichMediaSettings),
    Name('/3D'): (Name('/3DD'),),
}

# Every entry point below runs under @explicit_conversion(). The sanitizer
# reads untrusted documents, where any value may have the wrong type. In
# explicit mode every value read is a pikepdf.Object, so a scalar where a
# dictionary belongs fails an isinstance check instead of arriving as a Python
# int or bool that lacks the object interface.
#
# The entries to remove are looked for in every dictionary of the document,
# direct or indirect, rather than by following the paths where the PDF
# specification puts them. Viewers find some in other places: PDF.js reads
# /Annots and /AA from the ancestors of a page, and PDFium reads /AA from the
# /Parent of a widget whether or not /AcroForm lists that field. PDFium also
# accepts a stream wherever a dictionary belongs, so a stream is treated here
# as the dictionary it has.


# Guard against pathological /Next chains, such as those built from inline
# (direct) action dictionaries, which cannot be deduplicated by object id. A
# chain is severed at this depth, so anything deeper does not survive.
_MAX_CHAIN_DEPTH = 50


def _all_pages(pdf: Pdf) -> Iterator[Object]:
    """Yield every page object of *pdf* once, including template pages.

    A template page is hidden: it is referenced from the /Templates name tree
    and is not in the page tree. The /Pages name tree should name only pages
    that are in the page tree, but a malformed document may do otherwise.

    See ISO 32000-2:2020, 12.7.7.
    """
    visited = ObjectSet()
    for page in pdf.pages:
        if visited.add(page.obj):
            yield page.obj

    names = pdf.Root.get(Name.Names)
    if not isinstance(names, (Dictionary, Stream)):
        return
    stack = [names.get(Name.Templates), names.get(Name.Pages)]
    while stack:
        node = stack.pop()
        if not isinstance(node, (Dictionary, Stream)) or not visited.add(node):
            continue
        # Read the tree directly: a damaged one must not hide its pages.
        entries = node.get(Name.Names)
        if isinstance(entries, Array):
            for entry in entries:
                if isinstance(entry, (Dictionary, Stream)) and visited.add(entry):
                    yield entry
        kids = node.get(Name.Kids)
        if isinstance(kids, Array):
            stack.extend(kids)


def _is_action_dict(obj: Object | None) -> bool:
    """Return True if *obj* looks like a PDF action dictionary.

    Action dictionaries carry an ``/S`` (subtype) key whose value is a Name.
    Streams are permitted because an action's dictionary part may, rarely, be
    attached to a stream object.
    """
    if not isinstance(obj, (Dictionary, Stream)):
        return False
    return isinstance(obj.get(Name.S), Name)


def _is_targeted_action(obj: Object, targets: frozenset[Name]) -> bool:
    """Return True if *obj* is an action dict to remove for *targets*.

    That is an action whose subtype is in *targets* or, when JavaScript is
    targeted, a Rendition action that :func:`_strip_embedded_script` left with
    neither /JS nor /OP: one of the two is required, so it does nothing.
    """
    if not _is_action_dict(obj):
        return False
    subtype = obj.get(Name.S)
    if not isinstance(subtype, Name):
        return False
    if subtype in targets:
        return True
    return (
        Name.JavaScript in targets
        and subtype == Name.Rendition
        and Name.JS not in obj
        and Name.OP not in obj
    )


def _strip_embedded_script(action: Object, targets: frozenset[Name]) -> None:
    """Remove the /JS script of a non-JavaScript action, in place.

    Does nothing unless JavaScript is targeted. A Rendition action may carry
    its own /JS script, which is executed when the action is triggered. If it
    also has an /OP media operation, that is the fallback for a viewer that
    cannot run JavaScript, so it is kept.

    See ISO 32000-2:2020, Table 218 (ISO 32000-1:2008, 12.6.4.13, Table 214).
    """
    if Name.JavaScript not in targets or action.get(Name.S) == Name.JavaScript:
        return
    if Name.JS in action:
        del action[Name.JS]


def _hides_targeted_action(value: Object, targets: frozenset[Name]) -> bool:
    """Return True if a malformed slot value leads to an action to remove.

    For a slot that holds something other than an action dictionary, such as an
    array of actions or a dictionary with /Next but no /S. PDF.js runs the
    actions it finds in these.
    """
    return any(
        action.get(Name.S) in targets
        or (Name.JavaScript in targets and Name.JS in action)
        for action in _possible_actions(value)
    )


def _as_actions(next_obj: Object) -> list[Object]:
    """Normalize a /Next value (single action dict or Array) to a list."""
    if isinstance(next_obj, Array):
        return list(next_obj)
    return [next_obj]


def _neutralize_next_chain(
    action: Object,
    targets: frozenset[Name],
    seen: ObjectSet,
    done: ObjectSet,
    depth: int = 0,
) -> None:
    """Prune targeted actions from *action*'s /Next chain, in place.

    A pruned node's own (already-cleaned) /Next survivors are grafted upward so
    that legitimate downstream actions are preserved.

    *seen* holds every action reached, and *done* those whose chain is already
    clean. Actions may be shared with other slots, so a repeat of a clean action
    is kept; only one that would close a cycle is dropped. A repeated targeted
    action is not grafted again, which bounds the size of the result.
    """
    next_obj = action.get(Name.Next)
    if next_obj is None:
        return
    if depth >= _MAX_CHAIN_DEPTH:
        # Too deep to examine safely (a pathological /Next chain). Fail
        # closed by severing the unexamined tail: leaving it in place lets a
        # targeted action buried past the cap survive the sanitizer, and the
        # graft below could even promote it to a shallower position.
        del action[Name.Next]
        return

    survivors: list[Object] = []
    for child in _as_actions(next_obj):
        # Fail closed: /Next may hold only action dictionaries. Anything else,
        # such as a nested array, cannot be examined, so it is dropped.
        if not _is_action_dict(child):
            continue
        if child in done:
            if not _is_targeted_action(child, targets):
                survivors.append(child)
            continue
        if not seen.add(child):
            continue
        # Clean the child's own chain first, so grafted survivors are clean.
        _neutralize_next_chain(child, targets, seen, done, depth + 1)
        done.add(child)
        _strip_embedded_script(child, targets)
        if _is_targeted_action(child, targets):
            # Drop this child, but keep anything still hanging off its /Next.
            grafted = child.get(Name.Next)
            if grafted is not None:
                survivors.extend(_as_actions(grafted))
        else:
            survivors.append(child)

    if not survivors:
        del action[Name.Next]
    elif len(survivors) == 1:
        action[Name.Next] = survivors[0]
    else:
        action[Name.Next] = Array(survivors)


def _hoist_successors(holder: Object, key: Name, action: Object) -> None:
    """Put *action*'s cleaned /Next survivors in its place, in place.

    Called when the action filling a slot is itself removed. The slot holds one
    action dictionary, not an array, so when several survivors remain the first
    takes the slot and the others move onto its own /Next, which is the order a
    viewer would have performed them in anyway. That is done to a copy, because
    other slots may refer to the same action.
    """
    next_obj = action.get(Name.Next)
    successors = [] if next_obj is None else _as_actions(next_obj)
    if not successors:
        del holder[key]
        return
    first, rest = successors[0], successors[1:]
    if rest:
        first_next = first.get(Name.Next)
        tail = [] if first_next is None else _as_actions(first_next)
        chained = tail + rest
        first = Dictionary(dict(first.items()))
        first[Name.Next] = chained[0] if len(chained) == 1 else Array(chained)
    holder[key] = first


def _neutralize_slot(
    holder: Object,
    key: Name,
    targets: frozenset[Name],
    *,
    hoist: bool = True,
) -> None:
    """Neutralize a single-action slot, e.g. an annotation's /A.

    If the action's subtype is targeted it is removed and the survivors of its
    own /Next chain take the slot, or the slot is deleted if *hoist* is False;
    otherwise the chain is pruned in place. A slot that holds anything but an
    action is deleted if a targeted action can be reached from it, and is
    otherwise left alone: /OpenAction may be a destination, and the /A of a
    structure element holds attributes.
    """
    action = holder.get(key)
    if action is None:
        return
    if not _is_action_dict(action):
        if _hides_targeted_action(action, targets):
            del holder[key]
        return
    _strip_embedded_script(action, targets)
    targeted = _is_targeted_action(action, targets)
    if targeted and not hoist:
        del holder[key]
        return
    seen = ObjectSet([action])
    if targeted:
        # Clean the chain before hoisting, so a targeted action cannot be
        # promoted into the slot it was chained behind.
        _neutralize_next_chain(action, targets, seen, ObjectSet())
        _hoist_successors(holder, key, action)
        return
    _neutralize_next_chain(action, targets, seen, ObjectSet())


def _neutralize_additional_actions(
    holder: Object,
    targets: frozenset[Name],
    script_events: frozenset[Name] = frozenset(),
) -> None:
    """Neutralize every event in *holder*'s /AA additional-actions dictionary.

    An event in *script_events* may hold only an ECMAScript action, so no other
    action takes the place of one removed from it.

    The /AA dictionary is dropped if it becomes empty.
    """
    aa = holder.get(Name.AA)
    if not isinstance(aa, (Dictionary, Stream)):
        return
    for event_key in list(aa.keys()):
        event = Name(event_key)
        _neutralize_slot(aa, event, targets, hoist=event not in script_events)
    if len(aa.keys()) == 0:
        del holder[Name.AA]


def _sanitize_actions(pdf: Pdf, targets: frozenset[Name]) -> None:
    """Neutralize targeted actions in every action slot of the document."""
    pages = ObjectSet(_all_pages(pdf))
    for holder in _holders(pdf, [str(key) for key in (*_ACTION_SLOTS, Name.AA)]):
        for key in _ACTION_SLOTS:
            _neutralize_slot(holder, key, targets)
        script_events = _CATALOG_SCRIPT_EVENTS | _FIELD_SCRIPT_EVENTS
        if holder in pages or holder.get(Name.Type) == Name.Pages:
            script_events = frozenset()
        _neutralize_additional_actions(holder, targets, script_events)


@explicit_conversion()
@_holding_pdf_lock
def remove_javascript(pdf: Pdf) -> None:
    """Remove JavaScript that a PDF viewer would execute, in place.

    Purges document-level named JavaScript (the ``/Root/Names/JavaScript``
    name tree) and every ``/JavaScript`` action reachable from document, page,
    navigation node, annotation, form-field, and outline (bookmark) action
    slots, including actions chained via ``/Next``. A script carried by an
    action of another subtype (the ``/JS`` entry of a ``/Rendition`` action) is
    removed too; a ``/Rendition`` action left with no ``/OP`` operation is
    removed. Hidden template pages, which are not in the page tree, are included.

    Page content, annotations (minus their scripts), form fields, and metadata
    are left in place. Note that PDF JavaScript can alter how a document
    renders, so removing it may change the result; in practice most documents
    are designed to display correctly without it.

    The main legitimate use of PDF JavaScript is interactive form validation;
    removing it may break that. Most PDF viewers other than Acrobat do not
    fully execute PDF JavaScript and warn about or disable it.

    Scripts that are not actions are out of scope: those in 3D and rich media
    content, which :func:`remove_multimedia` detaches from their annotations,
    and those inside XFA forms, which are not removed.

    This function neutralizes the places where a standard viewer looks for
    JavaScript actions to execute, whether the script is a string or a stream.
    It does not promise to remove all data that might parse as JavaScript, or as
    executable code in any other format. Streams and strings are not searched
    for code, so a script that no action refers to, or that is stored under a
    key the PDF specification does not define, is left alone. A ``.js`` file
    attached to the PDF is also kept, unless :func:`remove_attachments` is
    called.

    The streams of removed scripts become unreferenced, and are dropped when the
    PDF is saved with :meth:`pikepdf.Pdf.save`. Until then, they may still
    appear in :attr:`pikepdf.Pdf.objects`.

    This operation is idempotent and safe to call on a PDF that contains no
    JavaScript.

    Args:
        pdf: The PDF to modify in place.

    Note:
        To scrub document metadata, use
        :meth:`pikepdf.Pdf.open_metadata` with ``set_pikepdf_as_editor=False``
        instead; this function does not touch metadata.
    """
    _sanitize_actions(pdf, _JS_SUBTYPES)
    _drop_named_javascript(pdf)


def _drop_named_javascript(pdf: Pdf) -> None:
    """Drop the document-level ``/Root/Names/JavaScript`` name tree."""
    names = pdf.Root.get(Name.Names)
    if isinstance(names, (Dictionary, Stream)) and Name.JavaScript in names:
        del names[Name.JavaScript]


@explicit_conversion()
@_holding_pdf_lock
def remove_attachments(pdf: Pdf) -> None:
    """Remove all embedded files (attachments) from a PDF, in place.

    Clears the ``/Root/Names/EmbeddedFiles`` name tree (the
    :attr:`pikepdf.Pdf.attachments` mapping) and removes ``/AF`` (associated
    files) references from every object that carries one — the catalog, pages,
    annotations, XObjects, structure elements, and so on — and from the property
    lists of marked content, which may use ``/MCAF`` (ISO 32000-2:2020, 14.13).
    As a precaution, a reference is only removed if it points to an embedded
    file specification (one with an ``/EF`` or ``/RF`` entry), so an unrelated
    key that happens to be named ``/AF`` is left untouched. FileAttachment
    annotations are defanged by removing their embedded ``/FS`` file
    specification; the annotation itself is retained so page geometry is
    unchanged.

    This function concerns the files that PDF viewers normally present to the
    user as attached documents. A PDF can also embed files for its own use, and
    these are kept: use :func:`remove_multimedia` for the media of multimedia
    actions and annotations, and :func:`remove_external_access` for a file that
    an action such as ``/Launch`` or ``/GoToR`` refers to.

    Embedded files can be integral to a document, especially in digital-signing
    workflows, so remove them deliberately.

    This operation is idempotent and safe to call on a PDF that has no
    attachments.

    Args:
        pdf: The PDF to modify in place.
    """
    # This runs before clearing attachments, while the file specifications still
    # carry the entries that _is_embedded_file_spec() looks for.
    for holder in _holders(pdf, ['/AF', '/MCAF', '/Properties', '/FS']):
        for key in (Name.AF, Name.MCAF):
            if _af_holds_embedded_file(holder.get(key)):
                del holder[key]
        _empty_associated_file_properties(holder.get(Name.Properties))
        # Defang FileAttachment annotations: drop their /FS file specification
        # but keep the annotation so page geometry is unchanged.
        if holder.get(Name.Subtype) == Name.FileAttachment and Name.FS in holder:
            del holder[Name.FS]

    pdf.attachments.clear()

    # Belt and suspenders: drop the name tree key itself, in case an
    # associated-files-only embed isn't enumerated by the mapping above.
    names = pdf.Root.get(Name.Names)
    if isinstance(names, (Dictionary, Stream)) and Name.EmbeddedFiles in names:
        del names[Name.EmbeddedFiles]


def _is_embedded_file_spec(spec: Object | None) -> bool:
    """Return True if *spec* is a file specification that embeds a file.

    The file is in /EF, and files related to it are in /RF.
    """
    return isinstance(spec, (Dictionary, Stream)) and (
        Name.EF in spec or Name.RF in spec
    )


def _af_holds_embedded_file(af: Object | None) -> bool:
    """Return True if an /AF value points to an embedded-file specification.

    /AF normally holds an array of file specification dictionaries. A direct
    (non-array) file spec is tolerated for robustness. Returning False for
    anything else avoids stripping unrelated keys that merely happen to be
    named /AF.
    """
    candidates = af if isinstance(af, Array) else [af]
    return any(_is_embedded_file_spec(spec) for spec in candidates)


def _empty_associated_file_properties(properties: Object | None) -> None:
    """Empty each property list that is itself a list of embedded files.

    ISO 32000-2:2020, 14.13.5 has marked content refer to its associated files
    by naming a property list that is an array of file specifications. (An
    erratum later put the array in the /MCAF entry of a dictionary.) The name is
    used by the content stream, so it is kept, with an empty value.
    """
    if not isinstance(properties, (Dictionary, Stream)):
        return
    for key in list(properties.keys()):
        value = properties.get(key)
        if _af_holds_embedded_file(value):
            properties[key] = Array() if isinstance(value, Array) else Dictionary()


@explicit_conversion()
@_holding_pdf_lock
def remove_external_access(pdf: Pdf) -> None:
    """Neutralize actions that reach the network or filesystem, in place.

    Removes ``/URI``, ``/Launch``, ``/GoToR`` (remote go-to), ``/GoToE``
    (embedded go-to), ``/SubmitForm``, and ``/ImportData`` actions wherever they
    are reachable from document, page, navigation node, annotation, form-field,
    and outline (bookmark) action slots, including actions chained via
    ``/Next``.

    Link annotations are retained (so any visible underline or box is
    preserved) but their triggering action is removed. A link is then inert,
    unless the removed action chained to others that are kept.
    Visible content and metadata are left intact.

    URI actions are usually benign hyperlinks; this function is a separate
    opt-in so callers can decide whether to sever external access.

    This operation is idempotent and safe to call on a PDF that contains no
    such actions.

    Args:
        pdf: The PDF to modify in place.

    Note:
        To scrub document metadata, use
        :meth:`pikepdf.Pdf.open_metadata` with ``set_pikepdf_as_editor=False``
        instead; this function does not touch metadata.
    """
    _sanitize_actions(pdf, _EXTERNAL_SUBTYPES)


@explicit_conversion()
@_holding_pdf_lock
def remove_thumbnails(pdf: Pdf) -> None:
    """Remove embedded page thumbnails from a PDF, in place.

    Deletes the ``/Thumb`` thumbnail image stream from every page. Thumbnails
    are an optional convenience that viewers can regenerate on the fly, so
    removing them is safe; doing so reduces file size and avoids stale
    thumbnails that some editors fail to keep in sync with edited pages. A stale
    thumbnail can also leak the prior appearance of a page you intended to edit
    or redact.

    This operation is idempotent and safe to call on a PDF that has no
    thumbnails.

    Args:
        pdf: The PDF to modify in place.
    """
    for page in _all_pages(pdf):
        if Name.Thumb in page:
            del page[Name.Thumb]


@explicit_conversion()
@_holding_pdf_lock
def remove_search_index(pdf: Pdf) -> None:
    """Remove an embedded full-text search index from a PDF, in place.

    Adobe Acrobat can embed a full-text search index in a document to speed up
    searching. It is stored as a ``/SearchIndex`` entry in the catalog's
    ``/PieceInfo`` dictionary. This function removes that entry (and the
    ``/PieceInfo`` dictionary itself if it becomes empty); the index's data
    streams become unreferenced and are dropped when the PDF is saved.

    Removing the index reduces file size, re-enables Fast Web View (which an
    embedded index precludes), and avoids a stale index leaking content you
    intended to edit or redact. Non-Acrobat viewers do not use it.

    This operation is idempotent and safe to call on a PDF that has no embedded
    search index.

    Args:
        pdf: The PDF to modify in place.
    """
    piece_info = pdf.Root.get(Name.PieceInfo)
    if not isinstance(piece_info, Dictionary):
        return
    if Name.SearchIndex in piece_info:
        del piece_info[Name.SearchIndex]
    if len(piece_info.keys()) == 0:
        del pdf.Root[Name.PieceInfo]


@explicit_conversion()
@_holding_pdf_lock
def remove_multimedia(pdf: Pdf) -> None:
    """Remove multimedia and rich-media content from a PDF, in place.

    Neutralizes ``/Rendition``, ``/Movie``, ``/Sound``, and
    ``/RichMediaExecute`` actions (wherever reachable from document, page,
    navigation node, annotation, outline, and form-field action slots, including
    ``/Next`` chains), drops the document-level ``/Root/Names/Renditions`` name
    tree, and defangs media-bearing annotations by stripping their media
    references:

    * ``Movie`` annotations lose their ``/Movie`` dictionary;
    * ``Sound`` annotations lose their ``/Sound`` stream;
    * ``RichMedia`` annotations lose ``/RichMediaContent`` and
      ``/RichMediaSettings``;
    * ``3D`` annotations lose their ``/3DD`` 3D-data reference.

    ``Screen`` annotations are defanged by removing their ``/Rendition``
    action via the action walk above. In every case the annotation itself is
    retained so page geometry is unchanged.

    Multimedia handlers (Flash, embedded video, U3D/PRC 3D) are historically a
    source of parser vulnerabilities, and the underlying media can reference
    external URLs or files. ``Sound`` and ``Movie`` are deprecated in PDF 2.0.

    This operation is idempotent and safe to call on a PDF that contains no
    multimedia content.

    Args:
        pdf: The PDF to modify in place.
    """
    _sanitize_actions(pdf, _MULTIMEDIA_SUBTYPES)
    _remove_multimedia_structural(pdf)


def _remove_multimedia_structural(pdf: Pdf) -> None:
    """Drop the named-renditions tree and defang media-bearing annotations."""
    names = pdf.Root.get(Name.Names)
    if isinstance(names, (Dictionary, Stream)) and Name.Renditions in names:
        del names[Name.Renditions]

    media_keys = {str(key) for keys in _MEDIA_ANNOT_KEYS.values() for key in keys}
    for annot in _holders(pdf, sorted(media_keys)):
        subtype = annot.get(Name.Subtype)
        if not isinstance(subtype, Name):
            continue
        for key in _MEDIA_ANNOT_KEYS.get(subtype, ()):
            if key in annot:
                del annot[key]


@explicit_conversion()
@_holding_pdf_lock
def remove_web_capture(pdf: Pdf) -> None:
    """Remove Web Capture (spider) information from a PDF, in place.

    Deletes the catalog's ``/SpiderInfo`` dictionary, which Adobe Acrobat
    records when content is captured from the web. It stores source URLs and
    capture settings, so removing it drops potentially sensitive provenance
    that is otherwise invisible in the document, and is ignored by viewers that
    do not implement Web Capture.

    This operation is idempotent and safe to call on a PDF that has no Web
    Capture information.

    Args:
        pdf: The PDF to modify in place.
    """
    if Name.SpiderInfo in pdf.Root:
        del pdf.Root[Name.SpiderInfo]


@explicit_conversion()
@_holding_pdf_lock
def remove_private_app_data(pdf: Pdf) -> None:
    """Remove private application data (page-piece dictionaries), in place.

    Deletes the ``/PieceInfo`` page-piece dictionary of the document catalog, of
    every page, and of every form XObject, including nested forms and annotation
    appearance streams. PDF processors use ``/PieceInfo`` to store private,
    application-specific data (for example, an editor's own editable
    representation of the page) that the PDF specification does not interpret.

    Such data can fall out of sync with the visible document and leak content
    you intended to edit or redact. Removing it does not change how the document
    renders, but applications that wrote it lose their private editing state.

    This is a broader operation than :func:`remove_search_index`, which removes
    only the catalog's ``/PieceInfo/SearchIndex`` entry.

    ``/PieceInfo`` is the only private data this function removes, and only from
    the objects listed above, which are those where the PDF specification defines
    it. Third-party extensions to PDF may store information elsewhere, such as
    under keys of their own; pikepdf does not look for or remove it.

    This operation is idempotent and safe to call on a PDF that has no
    private application data.

    Args:
        pdf: The PDF to modify in place.
    """
    if Name.PieceInfo in pdf.Root:
        del pdf.Root[Name.PieceInfo]
    for page in _all_pages(pdf):
        if Name.PieceInfo in page:
            del page[Name.PieceInfo]
    # Form XObjects may also carry /PieceInfo (ISO 32000-2:2020, 14.5 and Table
    # 93). Streams are always indirect objects, so sweeping every object finds
    # each form however it is used: by a page, another form, or an annotation.
    for obj in pdf.objects:
        if (
            isinstance(obj, Stream)
            and obj.get(Name.Subtype) == Name.Form
            and Name.PieceInfo in obj
        ):
            del obj[Name.PieceInfo]


@explicit_conversion()
@_holding_pdf_lock
def remove_collection(pdf: Pdf) -> None:
    """Remove the PDF portfolio (collection) presentation, in place.

    Deletes the catalog's ``/Collection`` dictionary, which marks a document as
    a *PDF portfolio* (also called a PDF package) and configures how its
    embedded files are presented in a navigator UI. Removing it causes the
    document to be presented as an ordinary PDF showing its cover sheet.

    This does **not** remove the embedded files themselves; pair it with
    :func:`remove_attachments` if you want the attachments gone as well. A
    portfolio's navigator can also be driven by JavaScript, so consider
    :func:`remove_javascript` too.

    This operation is idempotent and safe to call on a PDF that is not a
    portfolio.

    Args:
        pdf: The PDF to modify in place.
    """
    if Name.Collection in pdf.Root:
        del pdf.Root[Name.Collection]


class Sanitizer:
    """A fluent builder that accumulates sanitization operations.

    Each ``remove_*`` method records an operation and returns ``self`` so calls
    can be chained. Nothing happens until :meth:`apply` is called with a PDF;
    this lets a single :class:`Sanitizer` be configured once and reused across
    many documents. The action-based removals (JavaScript, external access) are
    coalesced into a single traversal of the document when applied.

    The methods correspond to the module-level functions of the same name and
    have the same scope and caveats. Like those functions, the operations are
    deliberately limited to the curated, low-risk set; there is no "remove
    everything" option, because blanket removal of forms, annotations, or XFA
    usually destroys legitimate content.

    Example:
        Configure once, apply to many files::

            scrubber = (
                pikepdf.sanitize.Sanitizer()
                .remove_javascript()
                .remove_external_access()
                .remove_attachments()
            )
            for path in untrusted_paths:
                with pikepdf.open(path) as pdf:
                    scrubber.apply(pdf).save(out_dir / path.name)
    """

    def __init__(self) -> None:
        """Create an empty sanitizer with no operations recorded."""
        self._action_subtypes: set[Name] = set()
        self._drop_named_js = False
        self._structural: list[Callable[[Pdf], None]] = []

    def remove_javascript(self) -> Sanitizer:
        """Record removal of JavaScript. See :func:`remove_javascript`."""
        self._action_subtypes |= _JS_SUBTYPES
        self._drop_named_js = True
        return self

    def remove_external_access(self) -> Sanitizer:
        """Record removal of external-access actions.

        See :func:`remove_external_access`.
        """
        self._action_subtypes |= _EXTERNAL_SUBTYPES
        return self

    def remove_attachments(self) -> Sanitizer:
        """Record removal of embedded files. See :func:`remove_attachments`."""
        self._structural.append(remove_attachments)
        return self

    def remove_thumbnails(self) -> Sanitizer:
        """Record removal of page thumbnails. See :func:`remove_thumbnails`."""
        self._structural.append(remove_thumbnails)
        return self

    def remove_search_index(self) -> Sanitizer:
        """Record removal of an embedded search index.

        See :func:`remove_search_index`.
        """
        self._structural.append(remove_search_index)
        return self

    def remove_multimedia(self) -> Sanitizer:
        """Record removal of multimedia content. See :func:`remove_multimedia`."""
        self._action_subtypes |= _MULTIMEDIA_SUBTYPES
        self._structural.append(_remove_multimedia_structural)
        return self

    def remove_web_capture(self) -> Sanitizer:
        """Record removal of Web Capture info. See :func:`remove_web_capture`."""
        self._structural.append(remove_web_capture)
        return self

    def remove_private_app_data(self) -> Sanitizer:
        """Record removal of private application data.

        See :func:`remove_private_app_data`.
        """
        self._structural.append(remove_private_app_data)
        return self

    def remove_collection(self) -> Sanitizer:
        """Record removal of the portfolio view. See :func:`remove_collection`."""
        self._structural.append(remove_collection)
        return self

    @explicit_conversion()
    @_holding_pdf_lock
    def apply(self, pdf: Pdf) -> Pdf:
        """Apply the recorded operations to *pdf*, in place.

        The action-based removals run as a single combined traversal, followed
        by the structural removals in the order they were recorded.

        Args:
            pdf: The PDF to modify in place.

        Returns:
            The same ``pdf``, to allow further chaining, e.g.
            ``.apply(pdf).save(...)``.
        """
        if self._action_subtypes:
            _sanitize_actions(pdf, frozenset(self._action_subtypes))
        if self._drop_named_js:
            _drop_named_javascript(pdf)
        for operation in self._structural:
            operation(pdf)
        return pdf
