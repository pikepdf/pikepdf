# SPDX-FileCopyrightText: 2025 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

"""Objects that outlive the Pdf they were removed from.

A direct object adopted by a Pdf records a raw pointer to that document. If the
object is detached from the object graph and the Pdf is then closed, qpdf's
destructor never disconnects it, leaving a dangling pointer. pikepdf must
notice that the owner is gone rather than hand the stale pointer back to qpdf.
"""

from __future__ import annotations

import gc
import weakref
from io import BytesIO

import pytest

import pikepdf
from pikepdf import Array, Dictionary, Name, NameTree, NumberTree, String


class TestDetachedObjectOutlivesOwner:
    def test_dictionary_reinserted_into_new_pdf(self):
        pdf = pikepdf.new()
        d = Dictionary(A=1, B=Dictionary(C=2))
        pdf.Root.D = d
        assert d.is_owned_by(pdf)
        del pdf.Root.D
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        assert not d.is_owned_by(pdf2)
        pdf2.Root.X = d
        assert d.is_owned_by(pdf2)
        assert int(d.A) == 1
        assert int(d.B.C) == 2

    def test_with_same_owner_as_after_owner_death(self):
        pdf = pikepdf.new()
        d = Dictionary(A=1, B=Dictionary(C=2))
        pdf.Root.D = d
        del pdf.Root.D
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        adopted = d.with_same_owner_as(pdf2.Root)
        assert adopted.is_owned_by(pdf2)
        assert int(adopted.A) == 1
        assert int(adopted.B.C) == 2

    def test_same_owner_as_after_owner_death(self):
        pdf = pikepdf.new()
        d = Dictionary(A=1)
        pdf.Root.D = d
        del pdf.Root.D
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        assert not d.same_owner_as(pdf2.Root)

    def test_make_indirect_after_owner_death(self):
        pdf = pikepdf.new()
        d = Dictionary(A=1)
        pdf.Root.D = d
        del pdf.Root.D
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        indirect = pdf2.make_indirect(d)
        assert indirect.is_indirect
        assert indirect.is_owned_by(pdf2)

    def test_scalar_detached_from_dead_owner(self):
        pdf = pikepdf.new()
        pdf.Root.X = 42
        x = pdf.Root.get_raw('/X')
        assert x.is_owned_by(pdf)
        del pdf.Root.X
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        assert not x.is_owned_by(pdf2)
        pdf2.Root.Y = x
        assert int(pdf2.Root.get_raw('/Y')) == 42

    def test_parsed_direct_object_outlives_file(self, resources):
        pdf = pikepdf.open(resources / 'graph.pdf')
        mediabox = pdf.pages[0].obj.get_raw('/MediaBox')
        assert mediabox.is_owned_by(pdf)
        del pdf.pages[0].obj['/MediaBox']
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner

        pdf2 = pikepdf.new()
        assert not mediabox.is_owned_by(pdf2)
        pdf2.Root.Box = mediabox
        assert mediabox.is_owned_by(pdf2)
        assert len(mediabox) == 4

    def test_name_constant_still_usable(self):
        pdf = pikepdf.new()
        pdf.Root.T = Name.Page
        pdf.close()
        del pdf
        gc.collect()  # the QPDF is now destroyed; d keeps a dangling owner
        pdf2 = pikepdf.new()
        pdf2.Root.T = Name.Page
        assert pdf2.Root.T == Name.Page


def _document(attachment=True):
    """A Pdf to which this function's caller has the only reference."""
    with pikepdf.new() as src:
        src.add_blank_page()
        if attachment:
            src.attachments['a.txt'] = b'content'
        names = NameTree.new(src)
        names['key'] = String('value')
        src.Root.TestNames = names.obj
        numbers = NumberTree.new(src)
        numbers[1] = String('one')
        src.Root.TestNumbers = numbers.obj
        field = src.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                FT=Name.Tx,
                T=String('field'),
                Rect=[0, 0, 9, 9],
            )
        )
        src.pages[0].obj.Annots = Array([field])
        src.Root.AcroForm = Dictionary(Fields=Array([field]))
        bio = BytesIO()
        src.save(bio)
    bio.seek(0)
    return pikepdf.open(bio)


class Canary:
    pass


class TestViewKeepsPdfAlive:
    """Views that read their Pdf through a raw pointer must keep it alive."""

    def test_attachments_read(self):
        assert list(_document().attachments.keys()) == ['a.txt']
        assert len(_document().attachments) == 1
        assert 'a.txt' in repr(_document().attachments)
        assert _document().attachments._has_embedded_files
        assert list(_document(attachment=False).attachments) == []

    def test_attachments_item(self):
        attachments = _document().attachments
        gc.collect()
        assert attachments['a.txt'].get_file().read_bytes() == b'content'

    def test_attachments_write(self):
        attachments = _document().attachments
        gc.collect()
        attachments['b.txt'] = b'more'
        del attachments['a.txt']
        assert list(attachments) == ['b.txt']

    def test_acroform(self):
        acroform = _document().acroform
        gc.collect()
        assert acroform.exists
        assert [f.fully_qualified_name for f in acroform.fields] == ['field']

    def test_acroform_constructor(self):
        acroform = pikepdf.AcroForm(_document())
        gc.collect()
        assert acroform.exists
        assert len(acroform.fields) == 1

    def test_name_tree(self):
        pdf = _document()
        tree = NameTree(pdf.Root.TestNames)
        del pdf
        gc.collect()
        assert list(tree) == ['key']
        for i in range(100):  # enough to split nodes, which adds objects
            tree[f'{i:03}'] = String('x')
        del tree['key']
        assert len(tree) == 100

    def test_number_tree(self):
        pdf = _document()
        tree = NumberTree(pdf.Root.TestNumbers)
        del pdf
        gc.collect()
        assert list(tree) == [1]
        for i in range(2, 100):
            tree[i] = String('x')
        del tree[1]
        assert len(tree) == 98

    @pytest.mark.parametrize(
        'view',
        [
            lambda pdf: pdf.attachments,
            lambda pdf: pdf.acroform,
            lambda pdf: pikepdf.AcroForm(pdf),
            lambda pdf: NameTree(pdf.Root.TestNames),
            lambda pdf: NumberTree(pdf.Root.TestNumbers),
        ],
        ids=['attachments', 'acroform', 'AcroForm', 'NameTree', 'NumberTree'],
    )
    def test_pdf_released_with_view(self, view):
        pdf = _document()
        # A Pdf has no weak references, but an attribute of it lives as long
        pdf.canary = canary = Canary()
        ref = weakref.ref(canary)
        del canary
        obj = view(pdf)
        del pdf
        gc.collect()
        assert ref() is not None
        del obj
        gc.collect()
        assert ref() is None

    def test_view_used_after_close(self):
        pdf = _document()
        attachments, acroform = pdf.attachments, pdf.acroform
        tree = NameTree(pdf.Root.TestNames)
        pdf.close()
        # What these find in a closed Pdf is unspecified; they must not crash
        for use in (lambda: list(attachments), lambda: acroform.fields, tree.keys):
            try:
                use()
            except (pikepdf.PdfError, ValueError, RuntimeError):
                pass
