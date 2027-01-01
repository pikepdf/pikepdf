# SPDX-FileCopyrightText: 2025 rakurtz, James R. Barlow
# SPDX-License-Identifier: CC0-1.0
from __future__ import annotations

import pytest

import pikepdf
from pikepdf import Matrix, Pdf, get_objects_with_ctm
from pikepdf.models.ctm import MatrixStack


# Crafted test PDF that contains 4 'Do' (Draw Object) operations
# However only three of those have a valid CTM
# First: 'Do' without previous 'cm' operation
# Second: 'Do' with 'cm' operation (100 0 0 100 100 100 cm)
# Third: 'Do' preceed by invalid 'cm' operation (0 cm)
# Fourth: 'Do' after invalid CTM has been popped off stack
@pytest.fixture
def ctm_cm(resources):
    with Pdf.open(resources / 'ctm_cm.pdf') as pdf:
        yield pdf


def test_get_matrices(ctm_cm):
    matrixes = [matrix for _, matrix in get_objects_with_ctm(ctm_cm.pages[0])]

    first = Matrix(1, 0, 0, 1, 0, 0)  # identity matrix
    second = Matrix(100, 0, 0, 100, 100, 100)
    # third drawn object doesn't have a valid CTM and is skipped
    fourth = Matrix(2, 0, 0, 2, 2, 2)

    assert len(matrixes) == 3
    assert matrixes[0] == first
    assert matrixes[1] == second
    # cm premultiplies the CTM, as specified for PDF
    assert matrixes[2] == fourth @ second
    assert matrixes[2] == Matrix(200, 0, 0, 200, 300, 300)


def test_get_matrices_explicit_mode(ctm_cm):
    """Malformed `cm` operands are skipped in either conversion mode.

    A one-operand `cm` reaches Matrix() as a scalar, which is a TypeError
    whether it is a native number or a pikepdf.Object.
    """
    with pikepdf.implicit_conversion():
        expected = [matrix for _, matrix in get_objects_with_ctm(ctm_cm.pages[0])]
    with pikepdf.explicit_conversion():
        assert [matrix for _, matrix in get_objects_with_ctm(ctm_cm.pages[0])] == (
            expected
        )


def test_get_matrices_scaled(ctm_cm):
    scale = Matrix(7, 0, 0, 7, 0, 0)
    matrixes = [matrix for _, matrix in get_objects_with_ctm(ctm_cm.pages[0], scale)]

    first = scale
    # The initial matrix applies to everything drawn, translations included
    second = Matrix(700, 0, 0, 700, 700, 700)
    # third drawn object doesn't have a valid CTM and is skipped
    fourth = Matrix(2, 0, 0, 2, 2, 2)

    assert len(matrixes) == 3
    assert matrixes[0] == first
    assert matrixes[1] == second
    assert matrixes[2] == fourth @ second
    assert matrixes[2] == Matrix(1400, 0, 0, 1400, 2100, 2100)


def test_cm_concatenation_order():
    # Translate, then scale: the scale applies in the translated coordinate
    # system, so the unit square is drawn at x=100..120, not x=200..220.
    pdf = Pdf.new()
    pdf.add_blank_page(page_size=(300, 100))
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b'1 0 0 1 100 0 cm 20 0 0 20 0 0 cm /Im1 Do')
    ((name, ctm),) = get_objects_with_ctm(page)
    assert name == '/Im1'
    assert ctm == Matrix(20, 0, 0, 20, 100, 0)
    assert ctm.transform((0, 0)) == (100, 0)
    assert ctm.transform((1, 1)) == (120, 20)


def test_matrix_stack_multiply_premultiplies():
    stack = MatrixStack()
    stack.multiply(Matrix(1, 0, 0, 1, 100, 0))
    stack.multiply(Matrix(2, 0, 0, 2, 0, 0))
    assert stack.ctm == Matrix(2, 0, 0, 2, 100, 0)


def test_underflow():
    stack = MatrixStack()
    for _ in range(4):
        stack.pop()
    assert stack.ctm == Matrix.identity()


def test_invalid_ctm():
    stack = MatrixStack()
    stack.invalidate_current_transformation_matrix()
    assert stack.ctm is None


def test_do_without_operands_is_skipped():
    # A malformed content stream may contain a `Do` with no name operand.
    # It draws nothing, so it is skipped like an object with an invalid CTM
    # instead of raising IndexError and losing the objects after it.
    pdf = Pdf.new()
    pdf.add_blank_page()
    page = pdf.pages[0]
    page.Contents = pdf.make_stream(b'Do 1 0 0 1 10 20 cm /Im1 Do')
    ((name, ctm),) = get_objects_with_ctm(page)
    assert name == '/Im1'
    assert ctm == Matrix(1, 0, 0, 1, 10, 20)
