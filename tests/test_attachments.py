# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: CC0-1.0

from __future__ import annotations

import datetime
import os
from hashlib import md5
from pathlib import Path

import pytest

import pikepdf
from pikepdf import Name, Pdf
from pikepdf._core import AttachedFileSpec


@pytest.fixture
def pal(resources):
    yield Pdf.open(resources / 'pal.pdf')


def test_attachment_crud(pal, resources, outpdf):
    assert hasattr(pal, 'attachments'), "no attachments interface"
    assert len(pal.attachments) == 0, "test file already has attachments"
    assert 'anything' not in pal.attachments, "attachment interface is quirky"

    rle = resources / 'rle.pdf'
    fs = AttachedFileSpec.from_filepath(pal, rle)
    rle_bytes = rle.read_bytes()

    pal.attachments['rle.pdf'] = fs

    assert len(pal.attachments) == 1, "attachment count not incremented"
    assert 'rle.pdf' in pal.attachments, "attachment filename not registered"
    assert 'rle.pdf' in repr(pal.attachments), "attachment filename not enumerated"

    pal.save(outpdf)

    with Pdf.open(outpdf) as output:
        assert len(output.attachments) == 1, "output had no attachment"
        assert 'rle.pdf' in output.attachments, "filename not present"
        rle_spec = output.attachments['rle.pdf']
        rle_file = rle_spec.get_file()
        assert rle_bytes == rle_file.read_bytes(), (
            "attachment not reproduced bit for bit"
        )

        del output.attachments['rle.pdf']
        assert 'rle.pdf' not in output.attachments, "del failed"
        assert len(output.attachments) == 0, "not removed"

    with Pdf.open(outpdf) as output:
        output.attachments.pop('rle.pdf')


def test_attachment_iter(pal):
    inputs = ['1', '2']

    for input_ in inputs:
        pal.attachments[f'filename {input_}'] = AttachedFileSpec(
            pal, input_.encode('ascii')
        )

    for filename in pal.attachments:
        fileno = filename.replace('filename ', '')
        assert fileno in inputs
        filespec = pal.attachments[filename]
        assert filespec.get_file().read_bytes().decode('ascii') in inputs


def test_filespec_types(pal, resources):
    some_bytes = b'just some bytes'
    some_path = resources / 'rle.pdf'
    assert isinstance(some_path, Path)

    fs_bytes = AttachedFileSpec(pal, some_bytes)
    assert fs_bytes.get_file().read_bytes() == some_bytes
    assert fs_bytes.filename == ''

    fs_path = AttachedFileSpec.from_filepath(pal, some_path)
    assert fs_path.get_file().read_bytes() == some_path.read_bytes()

    with pytest.raises(TypeError):
        fs_path.get_file(pikepdf.Array([1]))


def test_attachment_metadata(pal, data=b'some data', description='test filespec'):
    fs = AttachedFileSpec(pal, data, description=description)

    assert fs.description == description
    fs.description = 'xyz'
    assert fs.description == 'xyz'

    assert fs.relationship == Name.Unspecified
    fs.relationship = Name.Source
    assert fs.relationship == Name.Source

    attached_stream = fs.get_file()
    assert attached_stream.creation_date is None
    assert attached_stream.mod_date is None

    june_1 = datetime.datetime(2021, 6, 1, 1, 2, 3)

    attached_stream.creation_date = june_1
    attached_stream.mod_date = june_1
    assert attached_stream.creation_date == june_1
    assert attached_stream.mod_date == june_1

    assert attached_stream.size == len(data)

    assert attached_stream.mime_type == ''
    attached_stream.mime_type = 'text/plain'
    assert attached_stream.mime_type == 'text/plain'


def test_compound_attachment(pal):
    data = [b'data stream 1', b'data stream 2']
    filename = [b'filename of data stream 1', b'filename of data stream 2']

    fs = AttachedFileSpec(
        pal, data[0], description='test filespec', relationship=Name.Data
    )
    fs.filename = 'compound filespec'
    fs.obj.UF = filename[0]

    # Add another data stream to the underlying object
    fs.obj.EF.F = pal.make_stream(data[1], Type=Name.EmbeddedFile)
    fs.obj.F = filename[1]

    all_filenames = fs.get_all_filenames()
    assert len(all_filenames) == 2
    assert Name.F in all_filenames
    assert Name.UF in all_filenames
    assert all_filenames[Name.UF] == filename[0]
    assert all_filenames[Name.F] == filename[1]

    assert fs.get_file().read_bytes() == data[0]
    assert fs.get_file(Name.UF).read_bytes() == data[0]
    assert fs.get_file(Name.F).read_bytes() == data[1]

    assert fs.get_file().md5 == md5(data[0]).digest()
    assert fs.relationship == Name.Data

    pal.attachments['compound'] = fs


def test_from_str_filepath(pal, outdir):
    foofile = outdir / 'foo'
    foofile.touch()
    fs = AttachedFileSpec.from_filepath(
        pal, str(foofile), description='bar', relationship=Name.Data
    )
    assert os.sep not in fs.filename
    assert 'foo' in repr(fs)
    fs.filename = ''
    assert 'foo' not in repr(fs)
    assert 'AttachedFile' in repr(fs.get_file())
    assert fs.relationship == Name.Data


def test_attach_direct(pal):
    data = b'some data'
    pal.attachments['direct.txt'] = data
    assert pal.attachments['direct.txt'].get_file().read_bytes() == data


def test_attach_filespec_without_filename_adopts_the_key(pal):
    fs = AttachedFileSpec(pal, b'some data')
    assert fs.filename == ''
    pal.attachments['adopted.txt'] = fs
    assert pal.attachments['adopted.txt'].filename == 'adopted.txt'


def test_attach_filespec_keeps_its_own_filename(pal):
    fs = AttachedFileSpec(pal, b'some data', filename='own.txt')
    pal.attachments['key.txt'] = fs
    assert pal.attachments['key.txt'].filename == 'own.txt'


def test_attachments_mapping_protocol(pal):
    pal.attachments['a.txt'] = b'a'
    pal.attachments['b.txt'] = b'b'
    assert len(pal.attachments) == 2
    assert list(pal.attachments) == ['a.txt', 'b.txt']
    assert sorted(pal.attachments.keys()) == ['a.txt', 'b.txt']
    assert repr(pal.attachments) == "<pikepdf._core.Attachments: ['a.txt', 'b.txt']>"
    assert pal.attachments.get('nope') is None
    assert pal.attachments.get('nope', 42) == 42
    assert pal.attachments.pop('nope', None) is None
    with pytest.raises(KeyError, match='nope'):
        pal.attachments.pop('nope')
    with pytest.raises(KeyError, match='nope'):
        pal.attachments['nope']


def test_attached_file_read_bytes(pal):
    pal.attachments['a.txt'] = b'contents'
    assert pal.attachments['a.txt'].get_file().read_bytes() == b'contents'


def test_relationship_none_removes_it(pal):
    fs = AttachedFileSpec(pal, b'data', relationship=Name.Data)
    assert fs.relationship == Name.Data
    fs.relationship = None
    assert fs.relationship is None
    # /AFRelationship is gone, so removing it again has nothing to remove
    with pytest.raises(KeyError, match='AFRelationship'):
        fs.relationship = None


def _catalog_af(pdf):
    return [fs.objgen for fs in pdf.Root.get(Name.AF, pikepdf.Array())]


def test_attach_adds_filespec_to_catalog_af(pal):
    fs = AttachedFileSpec(pal, b'data', filename='a.txt')
    pal.attachments['a.txt'] = fs
    assert _catalog_af(pal) == [fs.obj.objgen]
    assert pal.Root.AF[0].AFRelationship == Name.Unspecified


def test_attach_bytes_adds_filespec_to_catalog_af(pal):
    pal.attachments['a.txt'] = b'data'
    assert _catalog_af(pal) == [pal.attachments['a.txt'].obj.objgen]


def test_reattach_does_not_duplicate_af_entry(pal):
    fs = AttachedFileSpec(pal, b'data', filename='a.txt')
    pal.attachments['a.txt'] = fs
    pal.attachments['a.txt'] = fs
    assert _catalog_af(pal) == [fs.obj.objgen]


def test_replace_attachment_replaces_af_entry(pal):
    old = AttachedFileSpec(pal, b'old', filename='a.txt')
    new = AttachedFileSpec(pal, b'new', filename='a.txt')
    pal.attachments['a.txt'] = old
    pal.attachments['a.txt'] = new
    assert _catalog_af(pal) == [new.obj.objgen]


def test_delete_attachment_removes_af_entry(pal):
    pal.attachments['a.txt'] = b'a'
    pal.attachments['b.txt'] = b'b'
    b_objgen = pal.attachments['b.txt'].obj.objgen
    del pal.attachments['a.txt']
    assert _catalog_af(pal) == [b_objgen]
    del pal.attachments['b.txt']
    assert Name.AF not in pal.Root


def test_attach_keeps_existing_af_entries(pal):
    other = pal.make_indirect(pikepdf.Dictionary(Type=Name.Filespec, F='x'))
    af = pal.make_indirect(pikepdf.Array([other]))
    pal.Root.AF = af
    pal.attachments['a.txt'] = b'a'
    del pal.attachments['a.txt']
    # The indirect array was edited in place, and entries not added for
    # attachments survive
    assert pal.Root.AF.objgen == af.objgen
    assert _catalog_af(pal) == [other.objgen]


def test_attach_leaves_malformed_af_alone(pal):
    pal.Root.AF = Name.Bogus
    pal.attachments['a.txt'] = b'a'
    assert pal.Root.AF == Name.Bogus
    del pal.attachments['a.txt']
    assert pal.Root.AF == Name.Bogus


def test_catalog_af_survives_save(pal, outpdf):
    pal.attachments['a.txt'] = b'a'
    pal.save(outpdf)
    with Pdf.open(outpdf) as pdf:
        assert _catalog_af(pdf) == [pdf.attachments['a.txt'].obj.objgen]
