# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""PdfMetadata - facade for XMP and DocumentInfo metadata."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from datetime import UTC, datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from warnings import warn

from pikepdf._version import __version__ as pikepdf_version
from pikepdf.models.metadata._constants import (
    XMP_NS_PDF,
    XMP_NS_PDFA_ID,
    XMP_NS_PDFX_ID,
    XMP_NS_XMP,
    clean,
)
from pikepdf.models.metadata._converters import DOCINFO_MAPPING, DocinfoMapping
from pikepdf.models.metadata._docinfo import DocinfoStore
from pikepdf.models.metadata._xmp import XmpDocument
from pikepdf.objects import Name, Stream

if TYPE_CHECKING:  # pragma: no cover
    from lxml.etree import QName, _Element

    from pikepdf import Pdf
    from pikepdf._core import Object


log = logging.getLogger(__name__)


class PdfMetadata(MutableMapping[str, Any]):
    """Read and edit the metadata associated with a PDF.

    The PDF specification contain two types of metadata, the newer XMP
    (Extensible Metadata Platform, XML-based) and older DocumentInformation
    dictionary. The PDF 2.0 specification removes the DocumentInformation
    dictionary.

    This primarily works with XMP metadata, but includes methods to generate
    XMP from DocumentInformation and will also coordinate updates to
    DocumentInformation so that the two are kept consistent.

    XMP metadata fields may be accessed using the full XML namespace URI or
    the short name. For example ``metadata['dc:description']``
    and ``metadata['{http://purl.org/dc/elements/1.1/}description']``
    both refer to the same field. Several common XML namespaces are registered
    automatically.

    See the XMP specification for details of allowable fields.

    To update metadata, use a with block.

    Example:
        >>> with pdf.open_metadata() as records:
        ...     records['dc:title'] = 'New Title'

    See Also:
        :meth:`pikepdf.Pdf.open_metadata`
    """

    # Keep DOCINFO_MAPPING at class level for backward compatibility
    DOCINFO_MAPPING: list[DocinfoMapping] = DOCINFO_MAPPING

    # Delegate namespace dicts to XmpDocument for backward compatibility
    NS: dict[str, str] = XmpDocument.NS
    REVERSE_NS: dict[str, str] = XmpDocument.REVERSE_NS

    def __init__(
        self,
        pdf: Pdf,
        pikepdf_mark: bool = True,
        sync_docinfo: bool = True,
        overwrite_invalid_xml: bool = True,
    ):
        """Construct PdfMetadata. Use Pdf.open_metadata() instead."""
        self._pdf = pdf
        self.mark = pikepdf_mark
        self.sync_docinfo = sync_docinfo
        self._updating = False
        self._overwrite_invalid_xml = overwrite_invalid_xml

        # Initialize XmpDocument with PDF's XMP data
        self._xmp_doc = self._load_xmp()
        # DocumentInfo entries that could not be copied into XMP when it was seeded
        # from DocumentInfo, so _update_docinfo must not delete them.
        self._uncopied_docinfo: set[str] = set()

        # Initialize DocinfoStore
        self._docinfo = DocinfoStore(pdf)

    def _load_xmp(self) -> XmpDocument:
        """Load XMP from PDF or create empty XmpDocument."""
        try:
            data = self._pdf.Root.Metadata.read_bytes()
        except AttributeError:
            data = b''

        return XmpDocument(data, overwrite_invalid_xml=self._overwrite_invalid_xml)

    def load_from_docinfo(
        self,
        docinfo: Object | Mapping[str, object],
        delete_missing: bool = False,
        raise_failure: bool = False,
    ) -> None:
        """Populate the XMP metadata object with DocumentInfo.

        Arguments:
            docinfo: a DocumentInfo, e.g pdf.docinfo
            delete_missing: if the entry is not DocumentInfo, delete the equivalent
                from XMP
            raise_failure: if True, raise any failure to convert docinfo;
                otherwise warn and continue

        A few entries in the deprecated DocumentInfo dictionary are considered
        approximately equivalent to certain XMP records. This method copies
        those entries into the XMP metadata.
        """

        def warn_or_raise(
            msg: str, e: Exception | None = None, stacklevel: int = 3
        ) -> None:
            if raise_failure:
                raise ValueError(msg) from e
            warn(msg, stacklevel=stacklevel)

        self._copy_docinfo(
            docinfo,
            delete_missing,
            lambda msg, e: warn_or_raise(msg, e, stacklevel=5),
        )
        valid_docinfo_names = {
            str(docinfo_name) for _, _, docinfo_name, _ in self.DOCINFO_MAPPING
        }
        extra_docinfo_names = {str(k) for k in docinfo.keys()} - valid_docinfo_names
        for extra in extra_docinfo_names:
            warn_or_raise(
                f"The metadata field {extra} with value '{docinfo.get(extra)!r}' "
                "has no XMP equivalent, so it was discarded",
            )

    def _copy_docinfo(
        self,
        docinfo: Object | Mapping[str, object],
        delete_missing: bool,
        on_failure: Callable[[str, Exception], None],
    ) -> set[str]:
        """Copy the DocumentInfo entries that have an XMP equivalent into XMP.

        Returns the names of the entries that could not be converted.
        """
        from lxml.etree import QName

        failed = set()
        for uri, shortkey, docinfo_name, converter in self.DOCINFO_MAPPING:
            qname = QName(uri, shortkey)
            # docinfo might be a dict or pikepdf.Dictionary, so lookup keys
            # by str(Name)
            val = docinfo.get(str(docinfo_name))
            if val is None:
                # Keys may be QName as well as the str that Mapping declares
                if delete_missing and qname in self:  # type: ignore[comparison-overlap]
                    del self[qname]
                continue
            try:
                val = str(val)
                if converter:
                    val = converter.xmp_from_docinfo(val)
                if not val:
                    continue
                self._setitem(qname, val, True)
            except (ValueError, AttributeError, NotImplementedError) as e:
                failed.add(str(docinfo_name))
                on_failure(
                    f"The metadata field {docinfo_name} could not be copied to XMP", e
                )
        return failed

    def __enter__(self) -> Self:
        """Open metadata for editing."""
        self._updating = True
        # Checked on each entry, not cached, so a reused object does not reseed
        # over XMP that an earlier block wrote; an empty or invalid /Metadata
        # stream counts as no XMP.
        if (
            self.sync_docinfo
            and len(self._xmp_doc) == 0
            and Name.Info in self._pdf.trailer
        ):
            # Without XMP, DocumentInfo is the only metadata the PDF has. Start from
            # it, or leaving the block would delete the entries that were not edited.
            with self._pdf.lock():
                self._uncopied_docinfo = self._copy_docinfo(
                    self._pdf.docinfo,
                    delete_missing=False,
                    on_failure=lambda msg, e: warn(msg, stacklevel=4),
                )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close metadata and apply changes."""
        try:
            if exc_type is not None:
                return
            self._apply_changes()
        finally:
            self._updating = False

    def _update_docinfo(self) -> None:
        """Update the PDF's DocumentInfo dictionary to match XMP metadata.

        The standard mapping is described here:
            https://www.pdfa.org/pdfa-metadata-xmp-rdf-dublin-core/
        """
        from lxml.etree import QName

        # Touch object to ensure it exists
        self._pdf.docinfo  # noqa: B018  # pylint: disable=pointless-statement
        for uri, element, docinfo_name, converter in self.DOCINFO_MAPPING:
            qname = QName(uri, element)
            try:
                value = self[qname]
            except KeyError:
                if (
                    docinfo_name in self._pdf.docinfo
                    and str(docinfo_name) not in self._uncopied_docinfo
                ):
                    del self._pdf.docinfo[docinfo_name]
                continue
            if converter:
                try:
                    value = converter.docinfo_from_xmp(value)
                except ValueError:
                    warn(
                        f"The DocumentInfo field {docinfo_name} could not be "
                        "updated from XMP",
                        stacklevel=4,
                    )
                    value = None
                except Exception as e:
                    raise ValueError(
                        "An error occurred while updating DocumentInfo field "
                        f"{docinfo_name} from XMP {qname} with value {value}"
                    ) from e
            if value is None:
                if docinfo_name in self._pdf.docinfo:
                    del self._pdf.docinfo[docinfo_name]
                continue
            self._docinfo.set(docinfo_name, clean(value))

    def _apply_changes(self) -> None:
        """Serialize our changes back to the PDF in memory.

        Depending how we are initialized, leave our metadata mark and producer.
        """
        from lxml.etree import QName

        with self._pdf.lock():
            if self.mark:
                # We were asked to mark the file as being edited by pikepdf
                self._setitem(
                    QName(XMP_NS_XMP, 'MetadataDate'),
                    datetime.now(UTC).isoformat(),
                    applying_mark=True,
                )
                self._setitem(
                    QName(XMP_NS_PDF, 'Producer'),
                    'pikepdf ' + pikepdf_version,
                    applying_mark=True,
                )
            xml = self._xmp_doc.to_bytes()
            self._pdf.Root.Metadata = Stream(self._pdf, xml)
            self._pdf.Root.Metadata[Name.Type] = Name.Metadata
            self._pdf.Root.Metadata[Name.Subtype] = Name.XML
            if self.sync_docinfo:
                self._update_docinfo()

    @classmethod
    def _qname(cls, name: QName | str) -> str:
        """Convert name to an XML QName.

        e.g. pdf:Producer -> {http://ns.adobe.com/pdf/1.3/}Producer
        """
        return XmpDocument.qname(name)

    @classmethod
    def register_xml_namespace(cls, uri: str, prefix: str) -> None:
        """Register a new XML/XMP namespace.

        Arguments:
            uri: The long form of the namespace.
            prefix: The alias to use when interpreting XMP.
        """
        XmpDocument.register_xml_namespace(uri, prefix)

    def _prefix_from_uri(self, uriname: str) -> str:
        """Given a fully qualified XML name, find a prefix.

        e.g. {http://ns.adobe.com/pdf/1.3/}Producer -> pdf:Producer
        """
        return self._xmp_doc.prefix_from_uri(uriname)

    def __contains__(self, key: object) -> bool:
        """Test if XMP key is in metadata."""
        from lxml.etree import QName

        if not isinstance(key, (str, QName)):
            raise TypeError(f"{key!r} must be str or QName")
        return key in self._xmp_doc

    def __getitem__(self, key: str | QName) -> Any:
        """Retrieve XMP metadata for key."""
        return self._xmp_doc[key]

    def __iter__(self) -> Iterator[str]:
        """Iterate through XMP metadata attributes and nodes."""
        return iter(self._xmp_doc)

    def __len__(self) -> int:
        """Return number of items in metadata."""
        return len(self._xmp_doc)

    def _setitem(
        self,
        key: str | QName,
        val: Any,
        applying_mark: bool = False,
    ) -> None:
        if not self._updating:
            raise RuntimeError("Metadata not opened for editing, use with block")

        qkey = self._qname(key)
        self._setitem_check_args(key, val, applying_mark, qkey)
        self._xmp_doc.set_value(key, val, _stacklevel=5)

    def _setitem_check_args(
        self, key: str | QName, val: Any, applying_mark: bool, qkey: str
    ) -> None:
        if (
            self.mark
            and not applying_mark
            and qkey
            in (
                self._qname('xmp:MetadataDate'),
                self._qname('pdf:Producer'),
            )
        ):
            # Complain if user writes self[pdf:Producer] = ... and because it will
            # be overwritten on save, unless self._updating_mark, in which case
            # the action was initiated internally
            log.warning(
                f"Update to {key} will be overwritten because metadata was opened "
                "with set_pikepdf_as_editor=True"
            )

    def __setitem__(self, key: str | QName, val: Any) -> None:
        """Set XMP metadata key to value.

        Values are converted to the type the XMP specification defines for
        the property. A :class:`datetime.datetime` assigned to a date valued
        property such as ``xmp:ModifyDate`` is encoded as ISO 8601, and a
        string assigned to an array valued property such as ``dc:creator``
        is wrapped in the array the specification requires.
        """
        return self._setitem(key, val, False)

    def __delitem__(self, key: str | QName) -> None:
        """Delete item from XMP metadata."""
        if not self._updating:
            raise RuntimeError("Metadata not opened for editing, use with block")
        del self._xmp_doc[key]

    def copy_properties(
        self,
        source: PdfMetadata | XmpDocument | bytes,
        keys: Iterable[str | QName],
        *,
        exclude: Iterable[str | QName] = (),
        overwrite: bool = False,
        strict: bool | None = None,
    ) -> list[str]:
        """Copy top-level properties from other XMP metadata, verbatim.

        Each property is copied with its whole value: every item of a
        language alternative, array order, structures, qualifiers and the
        namespace declarations they need. Properties are read from every
        top-level ``rdf:Description`` of the source, whatever its
        ``rdf:about``. Assigning a value read from the source would lose
        much of this, since reading returns only the default language of a
        language alternative, a :class:`set` for an ``rdf:Bag``, and nothing
        for a structure.

        A property's namespace need not be registered: the copy declares it,
        and it can be read by its qualified name, e.g.
        ``'{http://example.com/ns/}Name'``.

        The structure of each property pikepdf knows the type of is checked
        against it. A property that differs, such as a ``dc:creator`` that is
        not an ``rdf:Seq``, is still copied, with an
        :class:`pikepdf.XmpTypeWarning`; if ``strict``, :class:`TypeError`
        is raised instead, before anything is copied.

        DocumentInfo is updated from the copied properties when the ``with``
        block ends, as it is for assigned ones. If this metadata was opened
        with ``set_pikepdf_as_editor=True``, ``pdf:Producer`` and
        ``xmp:MetadataDate`` are then set by pikepdf, whatever was copied.

        Args:
            source: The metadata to copy from: another
                :class:`PdfMetadata`, which need not be opened for editing, an
                ``XmpDocument``, or XMP bytes.
            keys: Names of the properties to copy, as prefixed names such as
                ``'dc:creator'`` or qualified names. There is deliberately no
                default of copying everything: many properties, such as
                conformance claims and document identifiers, are true only of
                the document they came from. Use ``list(source)`` to copy
                every property when the source describes the same document,
                such as the input of a conversion.
            exclude: Names of properties not to copy.
            overwrite: If True, a property this document already has is
                replaced. If False, it is kept and the source's value is not
                copied.
            strict: Raise instead of warning when the structure of a
                property is not the one XMP defines. Defaults to the
                strictness this document was opened with.

        Example:
            >>> original = pikepdf.new()
            >>> src = original.open_metadata()
            >>> with pdf.open_metadata() as meta:
            ...     copied = meta.copy_properties(src, ['dc:contributor', 'dc:rights'])

        Returns:
            The qualified names of the properties copied, such as
            ``'{http://purl.org/dc/elements/1.1/}creator'``.
        """
        if not self._updating:
            raise RuntimeError("Metadata not opened for editing, use with block")
        if isinstance(source, PdfMetadata):
            source = source._xmp_doc
        return self._xmp_doc.copy_properties(
            source,
            keys,
            exclude=exclude,
            overwrite=overwrite,
            strict=strict,
            _stacklevel=3,
        )

    @property
    def recovered(self) -> bool:
        """True if the XMP could not be read as it was.

        The XMP was not well-formed or was not XMP, and was repaired, or
        replaced with empty XMP, as it was read. What this object holds may
        differ from the PDF's XMP, and it replaces the PDF's XMP when
        metadata opened for editing is saved. Open metadata with
        ``strict=True`` to raise an exception instead of repairing.
        """
        return self._xmp_doc.recovered

    @property
    def pdfa_status(self) -> str:
        """Return the PDF/A conformance level claimed by this PDF, or False.

        A PDF may claim to PDF/A compliant without this being true. Use an
        independent verifier such as veraPDF to test if a PDF is truly
        conformant.

        Returns:
            The conformance level of the PDF/A, or an empty string if the
            PDF does not claim PDF/A conformance. Possible valid values
            are: 1A, 1B, 2A, 2B, 2U, 3A, 3B, 3U, 4, 4E, 4F. Note that ISO
            standard typically refers to PDF/A-1b for example, using lower
            case; this function returns the value as it appears in the PDF,
            which is uppercase.
        """
        from lxml.etree import QName

        key_part = QName(XMP_NS_PDFA_ID, 'part')
        key_conformance = QName(XMP_NS_PDFA_ID, 'conformance')
        try:
            part: str = self[key_part]
        except KeyError:
            return ''
        try:
            conformance: str = self[key_conformance]
        except KeyError:
            # ISO 19005-4, 6.7.3: a PDF/A-4 file states a conformance level only
            # if it is PDF/A-4e or PDF/A-4f. The earlier parts require one.
            return part if part == '4' else ''
        return part + conformance

    @property
    def pdfx_status(self) -> str:
        """Return the PDF/X conformance level claimed by this PDF, or False.

        A PDF may claim to PDF/X compliant without this being true. Use an
        independent verifier such as veraPDF to test if a PDF is truly
        conformant.

        Returns:
            The conformance level of the PDF/X, or an empty string if the
            PDF does not claim PDF/X conformance.
        """
        from lxml.etree import QName

        pdfx_version = QName(XMP_NS_PDFX_ID, 'GTS_PDFXVersion')
        try:
            version: str = self[pdfx_version]
            return version
        except KeyError:
            return ''

    def __str__(self) -> str:
        """Convert XMP metadata to XML string."""
        return str(self._xmp_doc)

    # Backward compatibility methods for internal API access
    def _load(self) -> None:
        """No-op for backward compatibility.

        Previously this triggered lazy loading of XMP. Now XMP is loaded
        immediately in __init__.
        """
        pass

    def _get_rdf_root(self) -> _Element:
        """Get the rdf:RDF root element.

        Provided for backward compatibility with code that accesses
        internal XMP structure.
        """
        return self._xmp_doc._get_rdf_root()

    def _get_xml_bytes(self, xpacket: bool = True) -> bytes:
        """Serialize XMP to XML bytes.

        Provided for backward compatibility.
        """
        return self._xmp_doc.to_bytes(xpacket=xpacket)
