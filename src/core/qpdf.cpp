// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#include "locked_bindings.h"
#include "pikepdf.h"
#include "qpdf_lock.h"

#include <nanobind/stl/optional.h>

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <memory>
#include <set>
#include <stdexcept>
#include <type_traits>

#include <qpdf/Buffer.hh>
#include <qpdf/BufferInputSource.hh>
#include <qpdf/Pl_Discard.hh>
#include <qpdf/QPDFAcroFormDocumentHelper.hh>
#include <qpdf/QPDFEmbeddedFileDocumentHelper.hh>
#include <qpdf/QPDFExc.hh>
#include <qpdf/QPDFLogger.hh>
#include <qpdf/QPDFObjGen.hh>
#include <qpdf/QPDFOutlineDocumentHelper.hh>
#include <qpdf/QPDFPageDocumentHelper.hh>
#include <qpdf/QPDFPageLabelDocumentHelper.hh>
#include <qpdf/QPDFSystemError.hh>
#include <qpdf/QPDFWriter.hh>
#include <qpdf/QPDFXRefEntry.hh>

#include "jbig2-inl.h"
#include "mmap_inputsource-inl.h"
#include "object.h"
#include "pipeline.h"
#include "qpdf_inputsource-inl.h"
#include "qpdf_pagelist.h"
#include "utils.h"

namespace {

enum access_mode_e { access_default, access_stream, access_mmap, access_mmap_only };

} // namespace

// A cross-reference table entry is a copy of three numbers, and refers to no Pdf.
template <>
struct LockOwner<QPDFXRefEntry> : NoLock {};

namespace {

// Holds the locks of the Pdfs that own some values, for the length of a with
// block. Python code that changes more than one Pdf in several steps uses this
// rather than nesting Pdf.lock(), which takes the locks in whatever order the
// code names them. A binding it calls meanwhile takes them in the registry's
// order, and two threads that take the same pair in different orders deadlock.
// MultiQpdfLockGuard always uses the registry's order.
//
// The owners are looked up when the block is entered. Values that are not a
// Pdf, an object or an object helper, and objects that belong to no Pdf, are
// ignored. One instance must not be entered by two threads at once.
class OwnerLock {
public:
    explicit OwnerLock(py::iterable items)
    {
        for (auto item : items)
            items_.append(item);
    }

    void enter()
    {
        if (guard_)
            throw py::value_error("_OwnerLock is already held");
        std::vector<QPDF *> owners;
        for (auto item : items_) {
            if (auto *q = owner_of(item))
                owners.push_back(q);
        }
        guard_ = std::make_unique<MultiQpdfLockGuard>(owners);
    }

    void exit() { guard_.reset(); }

private:
    // The Pdf of each item, but never unowned_mutex() for an item that belongs
    // to no Pdf: this lock is held while Python code runs, which may go on to
    // take a Pdf lock, and unowned_mutex() must not be held while doing so.
    static QPDF *owner_of(py::handle item)
    {
        if (py::isinstance<QPDF>(item))
            return &py::cast<QPDF &>(item);
        if (py::isinstance<QPDFObjectHandle>(item))
            return py::cast<QPDFObjectHandle &>(item).getOwningQPDF();
        if (py::isinstance<QPDFObjectHelper>(item))
            return py::cast<QPDFObjectHelper &>(item).getObjectHandle().getOwningQPDF();
        return nullptr;
    }

    py::list items_;
    std::unique_ptr<MultiQpdfLockGuard> guard_;
};

} // namespace

template <>
struct LockOwner<OwnerLock> : NoLock {};

static QpdfEntry &registry_entry(QPDF &q)
{
    auto *entry = QpdfRegistry::instance().lookup_entry(&q);
    if (!entry) {
        // LCOV_EXCL_START
        throw std::logic_error("Pdf is not present in the pikepdf QPDF registry");
        // LCOV_EXCL_STOP
    }
    return *entry;
}

// Create a shared_ptr<QPDF> with a custom deleter that unregisters from the
// per-QPDF mutex registry. This ensures cleanup even if the user never
// explicitly calls close().
//
// Every QPDF that becomes a pikepdf.Pdf must pass through here, however it was
// created: a QPDF that is not registered has no lock, and every guard taken
// on it or on its objects silently does nothing.
std::shared_ptr<QPDF> register_qpdf(std::unique_ptr<QPDF> owned, ConversionMode mode)
{
    auto q = std::shared_ptr<QPDF>(owned.release(), [](QPDF *p) {
        // Objects do not keep their Pdf alive, so another thread may be using
        // one of this document's objects right now. Take the document's lock
        // for the whole teardown: that waits for any such operation to finish,
        // and makes one that starts meanwhile wait until ~QPDF has disconnected
        // the objects. The document stays registered until it has been
        // deleted, so that a thread which read the owner of an object just
        // before ~QPDF cleared it still finds this lock to wait on. The guard
        // keeps the registry entry, and so the mutex, alive to the end.
        QpdfLockGuard lock(p, std::nothrow);
        auto &registry = QpdfRegistry::instance();
        registry.begin_teardown();
        // Disconnect every direct object this document adopted before the QPDF
        // is destroyed, so no Python-held object is left pointing at freed
        // memory. Must happen while *p is still valid.
        if (auto *entry = lock.entry())
            entry->disconnect_adopted(p);
        delete p;
        registry.unregister_qpdf(p, lock.entry());
        registry.end_teardown();
    });
    QpdfRegistry::instance().register_qpdf(q.get());
    registry_entry(*q).conversion_mode.store(mode, std::memory_order_relaxed);
    return q;
}

static std::shared_ptr<QPDF> make_registered_qpdf(
    ConversionMode mode = ConversionMode::unset)
{
    return register_qpdf(std::make_unique<QPDF>(), mode);
}

// Parse the conversion_mode= argument: None, 'implicit' or 'explicit'.
static ConversionMode parse_conversion_mode(py::handle mode)
{
    if (mode.is_none())
        return ConversionMode::unset;
    if (py::isinstance<py::str>(mode)) {
        auto s = py::cast<std::string>(mode);
        if (s == "implicit")
            return ConversionMode::implicit;
        if (s == "explicit")
            return ConversionMode::explicit_;
    }
    throw py::value_error("conversion_mode must be 'implicit', 'explicit' or None");
}

static py::object conversion_mode_to_py(ConversionMode mode)
{
    switch (mode) {
    case ConversionMode::implicit:
        return py::str("implicit");
    case ConversionMode::explicit_:
        return py::str("explicit");
    default:
        return py::none();
    }
}

static void qpdf_basic_settings(QPDF &q) // LCOV_EXCL_LINE
{
    q.setSuppressWarnings(true);
    q.setImmediateCopyFrom(true);
    q.setLogger(get_pikepdf_logger());
}

// qpdf takes passwords as C strings, so an embedded NUL would silently truncate
// the password. PDF 2.0 does not permit NUL in a password anyway: revision 6
// passwords pass through SASLprep, which prohibits ASCII control characters, and
// 0x00 is not defined in the PDFDocEncoding used by earlier revisions.
static std::string password_string(py::handle src, const char *what)
{
    std::string password = to_string(src);
    if (password.find('\0') != std::string::npos)
        throw py::value_error(
            (std::string(what) + " may not contain a NUL character").c_str());
    return password;
}

// Parse the PDF. qpdf throws std::range_error, not QPDFExc, for some numbers that
// are too large to use, which Python would see as a ValueError. The number came
// from the file, so report a damaged PDF.
static void process_input_source(QPDF &q,
    std::shared_ptr<InputSource> input_source,
    const std::string &password,
    const std::string &description)
{
    try {
        q.processInputSource(input_source, password.c_str());
    } catch (const std::range_error &e) {
        throw QPDFExc(qpdf_e_damaged_pdf, description, "", 0, e.what());
    }
}

// The holder for QPDF should still be shared_ptr because the Python Pdf.pages accessor
// needs to keep a reference to the QPDF, since users can do things like:
//  accessor = pdf.pages
//  del pdf
//  accessor[0]
//
// Bound as a static method that takes no Pdf, so the binding holds no lock. The
// new Pdf is not locked either while it is read with the GIL released: no other
// thread can reach it until this function returns it.
static std::shared_ptr<QPDF> open_pdf(OpaqueObject stream_arg,
    OpaqueObject password_arg,
    bool hex_password,
    bool ignore_xref_streams,
    bool suppress_warnings,
    bool attempt_recovery,
    bool inherit_page_attributes,
    access_mode_e access_mode,
    std::string description,
    bool closing_stream,
    OpaqueObject conversion_mode)
{
    py::object stream = stream_arg.object();
    // Validate before any I/O so a bad argument fails fast.
    auto mode = parse_conversion_mode(conversion_mode.handle());
    std::string password = password_string(password_arg.handle(), "Password");
    auto q = make_registered_qpdf(mode);

    qpdf_basic_settings(*q);
    q->setSuppressWarnings(suppress_warnings);
    if (auto entry = QpdfRegistry::instance().lookup_entry(q.get()))
        entry->warnings_suppressed.store(suppress_warnings, std::memory_order_relaxed);
    q->setPasswordIsHexKey(hex_password);
    q->setIgnoreXRefStreams(ignore_xref_streams);
    q->setAttemptRecovery(attempt_recovery);

    bool success = false;
    if (access_mode == access_default)
        access_mode = get_mmap_default() ? access_mmap : access_stream;

    if (access_mode == access_mmap || access_mode == access_mmap_only) {
        try {
            auto mmap_input_source =
                std::make_unique<MmapInputSource>(stream, description, closing_stream);
            auto input_source =
                std::shared_ptr<InputSource>(mmap_input_source.release());
            py::gil_scoped_release release;
            process_input_source(*q, input_source, password, description);
            success = true;
        } catch (const py::python_error &) {
            if (access_mode == access_mmap) {
                // Prepare to fallback to stream access
                stream.attr("seek")(0);
                access_mode = access_stream;
            } else {
                throw;
            }
        }
    }

    if (!success && access_mode == access_stream) {
        // If we opened the file ourselves, read from its file descriptor
        // directly rather than calling back into Python for every read. A
        // stream that was passed to us is only ever used through its methods.
        py::object fd = py::none();
        if (closing_stream)
            fd = py::module_::import_("pikepdf._io").attr("input_fd")(stream);
        std::shared_ptr<InputSource> input_source;
        if (!fd.is_none())
            input_source =
                std::make_shared<FdInputSource>(stream, py::cast<int>(fd), description);
        else
            input_source = std::make_shared<PythonStreamInputSource>(
                stream, description, closing_stream);
        py::gil_scoped_release release;
        process_input_source(*q, input_source, password, description);
        success = true;
    }

    if (!success) {
        // LCOV_EXCL_START
        throw std::logic_error(
            "open_pdf: should have succeeded or thrown a Python exception");
        // LCOV_EXCL_STOP
    }

    if (inherit_page_attributes) {
        // This could be expensive for a large file, plausibly (not tested),
        // so release the GIL again.
        py::gil_scoped_release release;
        q->pushInheritedAttributesToPage();
    }

    if (!password.empty() && !q->isEncrypted()) {
        python_warning(
            "A password was provided, but no password was needed to open this PDF.");
    }

    return q;
}

// Open a Pdf from an input source containing qpdf JSON (as written by write_qpdf_json
// or `qpdf --json-output`). Mirrors open_pdf but for the JSON representation.
static std::shared_ptr<QPDF> open_pdf_json(
    OpaqueObject stream, std::string description, OpaqueObject conversion_mode)
{
    auto mode = parse_conversion_mode(conversion_mode.handle());
    auto q = make_registered_qpdf(mode);
    qpdf_basic_settings(*q);
    auto json_input =
        std::make_shared<PythonStreamInputSource>(stream.object(), description, false);
    q->createFromJSON(std::shared_ptr<InputSource>(json_input));
    return q;
}

namespace {

class PikeProgressReporter : public QPDFWriter::ProgressReporter {
public:
    PikeProgressReporter(py::object callback) { callback_ = callback; }

    ~PikeProgressReporter() override = default;

    void reportProgress(int percent) override
    {
        py::gil_scoped_acquire acquire;
        callback_(percent);
    }

private:
    py::object callback_;
};

} // namespace

static void update_xmp_pdfversion(QPDF &q, std::string version)
{
    auto impl =
        py::module_::import_("pikepdf._cpphelpers").attr("update_xmp_pdfversion");
    auto pypdf = py::cast(&q, py::rv_policy::reference);
    impl(pypdf, version);
}

static std::string encryption_password(
    py::dict encryption, const int encryption_level, const char *keyname)
{
    std::string result;
    if (encryption.contains(keyname)) {
        if (encryption[keyname].is_none())
            throw py::value_error((std::string("Encryption ") + keyname +
                                   " may not be None; use empty string?")
                    .c_str());
        auto password = password_string(
            encryption[keyname], (std::string("Encryption ") + keyname).c_str());
        if (encryption_level <= 4) {
            auto success = QUtil::utf8_to_pdf_doc(password, result);
            if (!success)
                throw py::value_error("Encryption level is R3/R4 and password is not "
                                      "encodable as PDFDocEncoding");
        } else {
            result = password;
        }
    }
    return result;
}

static void setup_encryption(QPDFWriter &w, py::object encryption_obj)
{
    std::string owner;
    std::string user;

    py::dict encryption;

    bool aes = true;
    bool metadata = true;
    std::map<std::string, bool> allow;
    int encryption_level = 6;

    if (py::isinstance<py::tuple>(encryption_obj)) {
        encryption = py::borrow<py::dict>(encryption_obj.attr("_asdict")());
    } else if (py::isinstance<py::dict>(encryption_obj)) {
        encryption = py::borrow<py::dict>(encryption_obj);
    } else {
        throw py::type_error(
            "encryption must be an Encryption object, dict, bool, or None");
    }

    if (encryption.contains("R")) {
        if (!py::isinstance<py::int_>(encryption["R"]))
            throw py::type_error("Encryption level 'R' must be an integer");
        encryption_level = py::cast<int>(encryption["R"]);
    }
    if (encryption_level < 2 || encryption_level > 6)
        throw py::value_error("Invalid encryption level: must be 2, 3, 4 or 6");

    if (encryption_level == 5) {
        python_warning("Encryption R=5 is deprecated");
    }

    owner = encryption_password(encryption, encryption_level, "owner");
    user = encryption_password(encryption, encryption_level, "user");

    if (encryption.contains("allow")) {
        auto pyallow = encryption["allow"];
        allow["accessibility"] = py::cast<bool>(pyallow.attr("accessibility"));
        allow["extract"] = py::cast<bool>(pyallow.attr("extract"));
        allow["modify_assembly"] = py::cast<bool>(pyallow.attr("modify_assembly"));
        allow["modify_annotation"] = py::cast<bool>(pyallow.attr("modify_annotation"));
        allow["modify_form"] = py::cast<bool>(pyallow.attr("modify_form"));
        allow["modify_other"] = py::cast<bool>(pyallow.attr("modify_other"));
        allow["print_lowres"] = py::cast<bool>(pyallow.attr("print_lowres"));
        allow["print_highres"] = py::cast<bool>(pyallow.attr("print_highres"));
    }
    if (encryption.contains("aes")) {
        if (py::isinstance<py::bool_>(encryption["aes"]))
            aes = py::cast<bool>(encryption["aes"]);
        else
            throw py::type_error("aes must be bool");
    } else {
        aes = (encryption_level >= 4);
    }
    if (encryption.contains("metadata")) {
        if (py::isinstance<py::bool_>(encryption["metadata"]))
            metadata = py::cast<bool>(encryption["metadata"]);
        else
            throw py::type_error("metadata must be bool");
    } else {
        metadata = (encryption_level >= 4);
    }

    if (metadata && encryption_level < 4) {
        throw py::value_error("Cannot encrypt metadata when R < 4");
    }
    if (aes && encryption_level < 4) {
        throw py::value_error("Cannot encrypt with AES when R < 4");
    }
    if (encryption_level == 6 && !aes) {
        throw py::value_error("When R = 6, AES encryption must be enabled");
    }
    if (metadata && !aes) {
        throw py::value_error(
            "Cannot encrypt metadata unless AES encryption is enabled");
    }

    qpdf_r3_print_e print;
    if (allow["print_highres"])
        print = qpdf_r3p_full;
    else if (allow["print_lowres"])
        print = qpdf_r3p_low;
    else
        print = qpdf_r3p_none;

    if (encryption_level == 6) {
        w.setR6EncryptionParameters(user.c_str(),
            owner.c_str(),
            allow["accessibility"],
            allow["extract"],
            allow["modify_assembly"],
            allow["modify_annotation"],
            allow["modify_form"],
            allow["modify_other"],
            print,
            metadata);
    } else if (encryption_level == 5) {
        w.setR5EncryptionParameters(user.c_str(),
            owner.c_str(),
            allow["accessibility"],
            allow["extract"],
            allow["modify_assembly"],
            allow["modify_annotation"],
            allow["modify_form"],
            allow["modify_other"],
            print,
            metadata);
    } else if (encryption_level == 4) {
        w.setR4EncryptionParametersInsecure(user.c_str(),
            owner.c_str(),
            allow["accessibility"],
            allow["extract"],
            allow["modify_assembly"],
            allow["modify_annotation"],
            allow["modify_form"],
            allow["modify_other"],
            print,
            metadata,
            aes);
    } else if (encryption_level == 3) {
        w.setR3EncryptionParametersInsecure(user.c_str(),
            owner.c_str(),
            allow["accessibility"],
            allow["extract"],
            allow["modify_assembly"],
            allow["modify_annotation"],
            allow["modify_form"],
            allow["modify_other"],
            print);
    } else if (encryption_level == 2) {
        w.setR2EncryptionParametersInsecure(user.c_str(),
            owner.c_str(),
            (print != qpdf_r3p_none),
            allow["modify_assembly"],
            allow["extract"],
            allow["modify_annotation"]);
    }
}

typedef std::pair<std::string, int> pdf_version_extension;

static pdf_version_extension get_version_extension(py::object ver_ext)
{
    std::string version = "";
    int extension = 0;
    try {
        version = py::cast<std::string>(ver_ext);
        extension = 0;
    } catch (const py::cast_error &) {
        try {
            auto version_ext = py::cast<pdf_version_extension>(ver_ext);
            version = version_ext.first;
            extension = version_ext.second;
        } catch (const py::cast_error &) {
            throw py::type_error("PDF version must be a tuple: (str, int)");
        }
    }
    return pdf_version_extension(version, extension);
}

// Set /Count of a /Pages node and its descendants to the number of pages
// beneath each, and return the count. qpdf repairs a damaged page tree when it
// loads it and keeps /Count right as pages are added or removed, but does not
// correct a /Count that was already wrong, which leaves an invalid page tree.
// NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit max_depth
static long long fix_page_tree_counts(
    QPDFObjectHandle node, QPDFObjGen::set &visited, int depth = 0)
{
    constexpr int max_depth = 100; // Same limit as qpdf's page tree traversal
    if (depth > max_depth || !visited.add(node.getObjGen()))
        return 0;
    long long count = 0;
    for (auto &kid : node.getKey("/Kids").aitems()) {
        if (!kid.isDictionary())
            continue;
        if (kid.hasKey("/Kids"))
            count += fix_page_tree_counts(kid, visited, depth + 1);
        else
            ++count;
    }
    auto old_count = node.getKey("/Count");
    if (!old_count.isInteger() || old_count.getIntValue() != count)
        node.replaceKey("/Count", QPDFObjectHandle::newInteger(count));
    return count;
}

// Call this when qpdf throws std::range_error while it saves q. qpdf accepts any
// digits as the version in the header, and only parses them to compare the version
// with another one while saving. If the version in the file is unusable, report a
// damaged PDF. Otherwise return, since the number may have come from the caller.
static void throw_if_version_out_of_range(QPDF &q)
{
    try {
        q.getVersionAsPDFVersion();
    } catch (const std::range_error &e) {
        throw QPDFExc(qpdf_e_damaged_pdf, q.getFilename(), "PDF version", 0, e.what());
    }
}

// The caller holds the lock of q, and the GIL, for the whole of the write. The
// output stream and the progress callback are Python code that runs under both.
static void save_pdf(QPDF &q,
    OpaqueObject stream_arg,
    bool static_id,
    bool preserve_pdfa,
    OpaqueObject min_version_arg,
    OpaqueObject force_version_arg,
    bool fix_metadata_version,
    bool compress_streams,
    OpaqueObject stream_decode_level_arg,
    qpdf_object_stream_e object_stream_mode,
    bool normalize_content,
    bool linearize,
    bool qdf,
    std::optional<py::callable> progress,
    OpaqueObject encryption_arg,
    bool recompress_flate,
    bool deterministic_id)
{
    py::object stream = stream_arg.object();
    py::object min_version = min_version_arg.object();
    py::object force_version = force_version_arg.object();
    py::object stream_decode_level = stream_decode_level_arg.object();
    py::object encryption = encryption_arg.object();

    // Only a page tree qpdf has loaded, and so repaired, is known to be sound
    // enough to count.
    if (q.everCalledGetAllPages()) {
        auto pages = q.getRoot().getKey("/Pages");
        if (pages.isDictionary()) {
            QPDFObjGen::set visited;
            fix_page_tree_counts(pages, visited);
        }
    }
    QPDFWriter w(q);

    if (static_id) {
        w.setStaticID(true);
    }
    if (deterministic_id) {
        w.setDeterministicID(true);
    }
    w.setNewlineBeforeEndstream(preserve_pdfa);

    if (!min_version.is_none()) {
        auto version_ext = get_version_extension(min_version);
        w.setMinimumPDFVersion(version_ext.first, version_ext.second);
    }
    w.setCompressStreams(compress_streams);
    if (!stream_decode_level.is_none()) {
        // Unconditionally calling setDecodeLevel has side effects, disabling
        // preserve encryption in particular
        w.setDecodeLevel(py::cast<qpdf_stream_decode_level_e>(stream_decode_level));
    } else if (!compress_streams) {
        // qpdf >= 11.10 defaults its decode level to 'generalized', which
        // decompresses (without recompressing) streams when compress_streams is
        // off, ballooning the output. Pin it to 'none' so we honor our
        // documented contract: compress_streams=False alone does not trigger
        // decompression unless stream_decode_level is also requested (#676).
        w.setDecodeLevel(qpdf_dl_none);
    }
    w.setObjectStreamMode(object_stream_mode);
    w.setRecompressFlate(recompress_flate);

    std::string description = py::cast<std::string>(py::repr(stream));

    // We must set up the output pipeline before we configure encryption.
    // For plain files, write to the file descriptor directly rather than
    // calling back into Python for every chunk.
    std::unique_ptr<Pipeline> output_pipe;
    py::object os_module = py::module_::import_("os");
    py::object fd = py::module_::import_("pikepdf._io").attr("output_fd")(stream);
    if (!fd.is_none()) {
        // Push out anything still buffered in the stream, and point the
        // descriptor at the stream's logical position.
        stream.attr("flush")();
        os_module.attr("lseek")(fd, stream.attr("tell")(), SEEK_SET);
        output_pipe =
            std::make_unique<Pl_FdOutput>(description.c_str(), py::cast<int>(fd));
    } else {
        output_pipe = std::make_unique<Pl_PythonOutput>(description.c_str(), stream);
    }
    w.setOutputPipeline(output_pipe.get());
    // Afterwards, move the stream to where the descriptor ended up, so the
    // stream's own notion of its position is not stale.
    auto resync_stream = [&]() {
        if (!fd.is_none())
            stream.attr("seek")(os_module.attr("lseek")(fd, 0, SEEK_CUR));
    };

    // Possibilities:
    // encryption=True -> preserve existing
    // encryption=False -> remove encryption
    // encryption=None -> remove encryption
    // encryption=<dict or NamedTuple> apply new encryption settings

    bool removing_encryption =
        encryption.is_none() || encryption.equal(py::bool_(false));
    if (!removing_encryption) {
        if ((normalize_content || !stream_decode_level.is_none())) {
            throw py::value_error("cannot save with encryption and normalize_content "
                                  "or stream_decode_level");
        }
    }
    bool preserving_encryption = encryption.equal(py::bool_(true));

    if (preserving_encryption) {
        if (!q.isEncrypted()) {
            throw py::value_error("can't preserve encryption parameters on "
                                  "a file with no encryption");
        }
        w.setPreserveEncryption(true); // Keep existing encryption
    } else if (removing_encryption) {
        // Note: encryption.equal(py::bool_(false)) != !preserving_encryption
        w.setPreserveEncryption(false); // Remove encryption
    } else {
        setup_encryption(w, encryption);
    }

    if (normalize_content && linearize) {
        throw py::value_error("cannot save with both normalize_content and linearize");
    }
    w.setContentNormalization(normalize_content);
    w.setLinearization(linearize);
    w.setQDFMode(qdf);

    if (!force_version.is_none()) {
        auto version_ext = get_version_extension(force_version);
        w.forcePDFVersion(version_ext.first, version_ext.second);
    }
    if (fix_metadata_version) {
        std::string final_version;
        try {
            final_version = w.getFinalVersion();
        } catch (const std::range_error &) {
            throw_if_version_out_of_range(q);
            throw;
        }
        update_xmp_pdfversion(q, final_version);
    }

    if (progress) {
        std::shared_ptr<QPDFWriter::ProgressReporter> reporter =
            std::make_shared<PikeProgressReporter>(*progress);
        w.registerProgressReporter(reporter);
    }

    try {
        try {
            w.write();
        } catch (const std::range_error &) {
            throw_if_version_out_of_range(q);
            throw;
        }
    } catch (...) {
        try {
            resync_stream();
        } catch (const py::python_error &) {
            // Report the original error, not this one
        }
        throw;
    }
    resync_stream();
}

void init_qpdf(py::module_ &m)
{
    QPDF::registerStreamFilter("/JBIG2Decode", &JBIG2StreamFilter::factory);

    py::enum_<qpdf_object_stream_e>(m, "ObjectStreamMode")
        .value("disable", qpdf_object_stream_e::qpdf_o_disable)
        .value("preserve", qpdf_object_stream_e::qpdf_o_preserve)
        .value("generate", qpdf_object_stream_e::qpdf_o_generate);

    py::enum_<qpdf_stream_decode_level_e>(m, "StreamDecodeLevel")
        .value("none", qpdf_stream_decode_level_e::qpdf_dl_none)
        .value("generalized", qpdf_stream_decode_level_e::qpdf_dl_generalized)
        .value("specialized", qpdf_stream_decode_level_e::qpdf_dl_specialized)
        .value("all", qpdf_stream_decode_level_e::qpdf_dl_all);

    py::enum_<qpdf_json_stream_data_e>(m, "JSONStreamData")
        .value("none", qpdf_json_stream_data_e::qpdf_sj_none)
        .value("inline", qpdf_json_stream_data_e::qpdf_sj_inline)
        .value("file", qpdf_json_stream_data_e::qpdf_sj_file);

    locked_class_<QPDFXRefEntry>(m, "XrefEntry", py::type_slots(pikepdf_gc_slots))
        .def_prop_ro("type", &QPDFXRefEntry::getType)
        .def_prop_ro("offset",
            [](QPDFXRefEntry &e) -> py::object {
                if (e.getType() != 1)
                    return py::none();
                return py::int_(e.getOffset());
            })
        .def_prop_ro("obj_stream_number",
            [](QPDFXRefEntry &e) -> py::object {
                if (e.getType() != 2)
                    return py::none();
                return py::int_(e.getObjStreamNumber());
            })
        .def_prop_ro("obj_stream_index",
            [](QPDFXRefEntry &e) -> py::object {
                if (e.getType() != 2)
                    return py::none();
                return py::int_(e.getObjStreamIndex());
            })
        .def("__repr__", [](QPDFXRefEntry &e) {
            switch (e.getType()) {
            case 1:
                return std::string("<pikepdf.XrefEntry type=1 offset=") +
                       std::to_string(e.getOffset()) + ">";
            case 2:
                return std::string("<pikepdf.XrefEntry type=2 obj_stream_number=") +
                       std::to_string(e.getObjStreamNumber()) +
                       " obj_stream_index=" + std::to_string(e.getObjStreamIndex()) +
                       ">";
            default:
                return std::string("<pikepdf.XrefEntry type=0 (free)>");
            }
        });

    locked_class_<OwnerLock>(m, "_OwnerLock", py::type_slots(pikepdf_gc_slots))
        .def_init([](py::iterable items) { return OwnerLock(items); })
        .def("__enter__", &OwnerLock::enter)
        .def(
            "__exit__",
            [](OwnerLock &self, OpaqueObject, OpaqueObject, OpaqueObject) {
                self.exit();
            },
            py::arg().none(),
            py::arg().none(),
            py::arg().none());

    py::enum_<QPDF::encryption_method_e>(m, "EncryptionMethod")
        .value("none", QPDF::encryption_method_e::e_none)
        .value("unknown", QPDF::encryption_method_e::e_unknown)
        .value("rc4", QPDF::encryption_method_e::e_rc4)
        .value("aes", QPDF::encryption_method_e::e_aes)
        .value("aesv3", QPDF::encryption_method_e::e_aesv3);

    py::enum_<access_mode_e>(m, "AccessMode")
        .value("default", access_mode_e::access_default)
        .value("stream", access_mode_e::access_stream)
        .value("mmap", access_mode_e::access_mmap)
        .value("mmap_only", access_mode_e::access_mmap_only);

    locked_class_<QPDF>(m, "Pdf", py::dynamic_attr())
        .def_static(
            "new",
            [](OpaqueObject conversion_mode) {
                auto mode = parse_conversion_mode(conversion_mode.handle());
                auto q = make_registered_qpdf(mode);
                q->emptyPDF();
                qpdf_basic_settings(*q);
                return q;
            },
            py::kw_only(),
            py::arg("conversion_mode") = py::none())
        .def_static("_open",
            open_pdf,
            py::arg("stream"),
            py::kw_only(),
            py::arg("password") = py::str(""),
            py::arg("hex_password") = false,
            py::arg("ignore_xref_streams") = false,
            py::arg("suppress_warnings") = true,
            py::arg("attempt_recovery") = true,
            py::arg("inherit_page_attributes") = true,
            py::arg("access_mode") = access_mode_e::access_default,
            py::arg("description") = "",
            py::arg("closing_stream") = false,
            py::arg("conversion_mode") = py::none())
        .def("__repr__",
            [](QPDF &q) {
                return std::string("<pikepdf.Pdf description='") + q.getFilename() +
                       std::string("'>");
            })
        .def_prop_rw("conversion_mode",
            // The mode is an atomic in the Pdf's registry entry. Neither
            // accessor reads or writes the QPDF, so neither takes its lock.
            unlocked([](QPDF &q) {
                return conversion_mode_to_py(
                    registry_entry(q).conversion_mode.load(std::memory_order_relaxed));
            }),
            unlocked([](QPDF &q, py::object mode) {
                registry_entry(q).conversion_mode.store(
                    parse_conversion_mode(mode), std::memory_order_relaxed);
            }),
            py::for_setter(py::arg("value").none()))
        .def_prop_ro("filename", [](QPDF &q) { return q.getFilename(); })
        .def_prop_ro("pdf_version", [](QPDF &q) { return q.getPDFVersion(); })
        .def_prop_ro("extension_level", [](QPDF &q) { return q.getExtensionLevel(); })
        .def_prop_ro("Root", [](QPDF &q) { return q.getRoot(); })
        .def_prop_ro("trailer", [](QPDF &q) { return q.getTrailer(); })
        .def_prop_ro(
            "pages",
            [](std::shared_ptr<QPDF> q) { return PageList(q); },
            py::rv_policy::reference_internal)
        .def_prop_ro("is_encrypted", [](QPDF &q) { return q.isEncrypted(); })
        .def_prop_ro("is_linearized", [](QPDF &q) { return q.isLinearized(); })
        .def(
            "check_linearization",
            [](QPDF &q, OpaqueObject stream_arg) {
                auto sys = py::module_::import_("sys");
                py::object stream = stream_arg.object();
                if (stream.is_none())
                    stream = sys.attr("stderr");
                auto old_stderr = sys.attr("stderr");
                sys.attr("stderr") = stream;
                try {
                    bool result = q.checkLinearization();
                    sys.attr("stderr") = old_stderr;
                    return result;
                } catch (...) {
                    sys.attr("stderr") = old_stderr;
                    throw;
                }
            },
            py::arg("stream") = py::none())
        .def("get_warnings", // this is a def because it modifies state by clearing
                             // warnings
            [](QPDF &q) {
                py::list warnings;
                for (auto w : q.getWarnings()) {
                    auto what_str = std::string(w.what());
                    py::bytes msg_bytes(what_str.data(), what_str.size());
                    warnings.append(msg_bytes.attr("decode")("utf-8", "replace"));
                }
                return warnings;
            })
        .def("show_xref_table", [](QPDF &q) { q.showXRefTable(); })
        .def("get_xref_table",
            [](QPDF &q) {
                std::map<std::pair<int, int>, QPDFXRefEntry> result;
                for (auto const &item : q.getXRefTable()) {
                    result[std::make_pair(item.first.getObj(), item.first.getGen())] =
                        item.second;
                }
                return result;
            })
        .def(
            "fix_dangling_references",
            [](QPDF &q, bool force) { q.fixDanglingReferences(force); },
            py::arg("force") = false)
        .def(
            "_write_qpdf_json",
            [](QPDF &q,
                OpaqueObject stream,
                qpdf_stream_decode_level_e decode_level,
                qpdf_json_stream_data_e json_stream_data,
                std::string file_prefix,
                int version) {
                Pl_PythonOutput output("json output", stream.object());
                std::set<std::string> wanted_objects;
                q.writeJSON(version,
                    &output,
                    decode_level,
                    json_stream_data,
                    file_prefix,
                    wanted_objects);
                // writeJSON intentionally does not finish() the pipeline.
                output.finish();
            },
            py::arg("stream"),
            py::kw_only(),
            py::arg("decode_level") = qpdf_stream_decode_level_e::qpdf_dl_generalized,
            py::arg("json_stream_data") = qpdf_json_stream_data_e::qpdf_sj_inline,
            py::arg("file_prefix") = "",
            py::arg("version") = 2)
        .def_static("_from_qpdf_json",
            open_pdf_json,
            py::arg("stream"),
            py::arg("description") = "",
            py::arg("conversion_mode") = py::none())
        .def(
            "_update_from_qpdf_json",
            [](QPDF &q, OpaqueObject stream, std::string description) {
                auto json_input = std::make_shared<PythonStreamInputSource>(
                    stream.object(), description, false);
                q.updateFromJSON(std::shared_ptr<InputSource>(json_input));
            },
            py::arg("stream"),
            py::arg("description") = "")
        .def(
            "_add_page",
            [](QPDF &q, QPDFObjectHandle &page, bool first = false) {
                q.addPage(page, first);
            },
            py::arg("page"),
            py::arg("first") = false)
        .def("remove_unreferenced_resources",
            [](QPDF &q) {
                QPDFPageDocumentHelper helper(q);
                helper.removeUnreferencedResources();
            })
        .def("_save",
            save_pdf,
            py::arg("stream"),
            py::kw_only(),
            py::arg("static_id") = false,
            py::arg("preserve_pdfa") = true,
            py::arg("min_version").none() = py::none(),
            py::arg("force_version").none() = py::none(),
            py::arg("fix_metadata_version") = true,
            py::arg("compress_streams") = true,
            py::arg("stream_decode_level").none() = py::none(),
            py::arg("object_stream_mode") = qpdf_object_stream_e::qpdf_o_preserve,
            py::arg("normalize_content") = false,
            py::arg("linearize") = false,
            py::arg("qdf") = false,
            py::arg("progress").none() = py::none(),
            py::arg("encryption").none() = py::none(),
            py::arg("recompress_flate") = false,
            py::arg("deterministic_id") = false)
        .def(
            "get_object",
            [](QPDF &q, std::pair<int, int> objgen) {
                return q.getObjectByID(objgen.first, objgen.second);
            },
            py::arg("objgen"))
        .def(
            "get_object",
            [](QPDF &q, int objid, int gen) { return q.getObjectByID(objid, gen); },
            py::arg("objid"),
            py::arg("gen"))
        .def_prop_ro(
            "objects",
            [](QPDF &q) { return q.getAllObjects(); },
            py::rv_policy::reference_internal)
        .def(
            "make_indirect",
            [](QPDF &q, QPDFObjectHandle &h) {
                refuse_to_steal(h, &q);
                if (h.isIndirect())
                    return q.makeIndirectObject(h);
                return make_direct_indirect(&q, h);
            },
            py::arg("h"))
        .def(
            "make_indirect",
            [](QPDF &q, EncodedObject const &obj) -> QPDFObjectHandle {
                auto encoded = obj.get();
                refuse_to_steal(encoded, &q);
                if (encoded.isIndirect())
                    return q.makeIndirectObject(encoded);
                return make_direct_indirect(&q, encoded);
            },
            py::arg("obj"))
        .def(
            "copy_foreign",
            [](QPDF &q, QPDFObjectHandle &h) -> QPDFObjectHandle {
                auto copied = q.copyForeignObject(h);
                // The copy's direct children are new objects in q, so give
                // them q as their owner, exactly as if they had been parsed
                // from q's own file.
                adopt_children_into(&q, copied);
                return copied;
            },
            py::arg("h"))
        .def("copy_foreign",
            [](QPDF &q, QPDFPageObjectHelper &poh) -> QPDFPageObjectHelper {
                PyErr_SetString(PyExc_NotImplementedError,
                    "Use pikepdf.Pdf.pages interface to copy "
                    "pages from one PDF to another.");
                throw py::python_error();
            })
        .def("_replace_object",
            [](QPDF &q, std::pair<int, int> objgen, QPDFObjectHandle &h) {
                q.replaceObject(objgen.first, objgen.second, h);
                // qpdf moves the value into the object already filed under
                // that number, so that existing references see it, and leaves
                // the handle passed in as a separate object that forwards to
                // it. Point the caller's handle at the real one, so that it
                // is the same object as every other reference.
                h = q.getObject(objgen.first, objgen.second);
            })
        .def("_count_orphaned_widgets",
            [](QPDF &q) -> size_t {
                // Build the reachable field-tree set using indirect objgens.
                // Per the PDF spec, form fields referenced from /AcroForm/Fields
                // must be indirect objects; direct-object fields are out of scope
                // for this best-effort orphan check.
                std::set<QPDFObjGen> field_tree;
                auto acro = q.getRoot().getKey("/AcroForm");
                if (acro.isDictionary()) {
                    auto fields = acro.getKey("/Fields");
                    if (fields.isArray()) {
                        std::vector<QPDFObjectHandle> stack;
                        for (auto &field : fields.aitems())
                            stack.push_back(field);
                        while (!stack.empty()) {
                            auto f = stack.back();
                            stack.pop_back();
                            if (!f.isDictionary())
                                continue;
                            if (f.isIndirect() &&
                                !field_tree.insert(f.getObjGen()).second)
                                continue;
                            auto kids = f.getKey("/Kids");
                            if (kids.isArray()) {
                                for (auto &kid : kids.aitems())
                                    stack.push_back(kid);
                            }
                        }
                    }
                }
                size_t orphans = 0;
                QPDFPageDocumentHelper dh(q);
                for (auto &page : dh.getAllPages()) {
                    auto annots = page.getObjectHandle().getKey("/Annots");
                    if (!annots.isArray())
                        continue;
                    for (auto &a : annots.aitems()) {
                        if (!a.isDictionary())
                            continue;
                        if (!a.getKey("/Subtype").isNameAndEquals("/Widget"))
                            continue;
                        bool found = false;
                        auto cur = a;
                        std::set<QPDFObjGen> visited;
                        for (int depth = 0; depth < 100 && cur.isDictionary();
                            ++depth) {
                            if (cur.isIndirect()) {
                                auto og = cur.getObjGen();
                                if (field_tree.count(og)) {
                                    found = true;
                                    break;
                                }
                                if (!visited.insert(og).second)
                                    break;
                            }
                            cur = cur.getKey("/Parent");
                        }
                        if (!found)
                            ++orphans;
                    }
                }
                return orphans;
            })
        .def("_swap_objects",
            [](QPDF &q, std::pair<int, int> objgen1, std::pair<int, int> objgen2) {
                QPDFObjGen o1(objgen1.first, objgen1.second);
                QPDFObjGen o2(objgen2.first, objgen2.second);
                q.swapObjects(o1, o2);
            })
        .def("_close", [](QPDF &q) { q.closeInputSource(); })
        .def("_check_document_structures",
            [](QPDF &q) {
                // Load the document-level structures that qpdf --check loads, so
                // that whatever validation they do is recorded as warnings.
                QPDFAcroFormDocumentHelper acroform(q);
                (void)acroform.getFormFields();
                QPDFEmbeddedFileDocumentHelper embedded_files(q);
                (void)embedded_files.hasEmbeddedFiles();
                QPDFPageLabelDocumentHelper page_labels(q);
                (void)page_labels.hasPageLabels();
                QPDFOutlineDocumentHelper outlines(q);
                (void)outlines.resolveNamedDest(QPDFObjectHandle::newString("dummy"));
                auto pages = QPDFPageDocumentHelper(q).getAllPages();
                if (!pages.empty()) {
                    (void)outlines.getOutlinesForPage(
                        pages.at(0).getObjectHandle().getObjGen());
                }
            })
        .def(
            "_decode_all_streams_and_discard",
            [](QPDF &q, std::optional<py::callable> progress) {
                // A retry starts at zero. Report progress for the whole check.
                std::shared_ptr<QPDFWriter::ProgressReporter> reporter;
                if (progress) {
                    reporter = std::make_shared<QPDFWriter::FunctionProgressReporter>(
                        [&progress, last = -1](int percent) mutable {
                            if (percent > last) {
                                py::gil_scoped_acquire acquire;
                                (*progress)(percent);
                                last = percent;
                            }
                        });
                }
                // QPDFWriter::write() is single-use, even if decoding fails.
                auto decode = [&q, &reporter](qpdf_stream_decode_level_e level) {
                    Pl_Discard discard;
                    QPDFWriter w(q);
                    w.setOutputPipeline(&discard);
                    w.setDecodeLevel(level);
                    w.setLinearization(false);
                    w.setCompressStreams(false);
                    w.setRecompressFlate(false);
                    if (reporter)
                        w.registerProgressReporter(reporter);
                    w.write();
                };
                try {
                    decode(qpdf_dl_all);
                } catch (py::python_error &e) {
                    auto cls_dependency_error =
                        py::module_::import_("pikepdf._exceptions")
                            .attr("DependencyError");
                    if (e.matches(cls_dependency_error)) {
                        python_warning(
                            "pikepdf is missing some specialized decoders "
                            "(probably jbig2dec) so not all stream contents can be "
                            "tested.");
                        decode(qpdf_dl_generalized);
                    } else {
                        throw; // LCOV_EXCL_LINE
                    }
                }
            },
            py::arg("progress").none() = py::none())
        .def_prop_ro(
            "_allow_accessibility", [](QPDF &q) { return q.allowAccessibility(); })
        .def_prop_ro("_allow_extract", [](QPDF &q) { return q.allowExtractAll(); })
        .def_prop_ro(
            "_allow_print_lowres", [](QPDF &q) { return q.allowPrintLowRes(); })
        .def_prop_ro(
            "_allow_print_highres", [](QPDF &q) { return q.allowPrintHighRes(); })
        .def_prop_ro(
            "_allow_modify_assembly", [](QPDF &q) { return q.allowModifyAssembly(); })
        .def_prop_ro("_allow_modify_form", [](QPDF &q) { return q.allowModifyForm(); })
        .def_prop_ro("_allow_modify_annotation",
            [](QPDF &q) { return q.allowModifyAnnotation(); })
        .def_prop_ro(
            "_allow_modify_other", [](QPDF &q) { return q.allowModifyOther(); })
        .def_prop_ro("_encryption_data",
            [](QPDF &q) {
                int R = 0;
                int P = 0;
                int V = 0;
                QPDF::encryption_method_e stream_method = QPDF::e_unknown;
                QPDF::encryption_method_e string_method = QPDF::e_unknown;
                QPDF::encryption_method_e file_method = QPDF::e_unknown;
                if (!q.isEncrypted(R, P, V, stream_method, string_method, file_method))
                    return py::dict();

                auto user_passwd = q.getTrimmedUserPassword();
                auto encryption_key = q.getEncryptionKey();

                py::dict result;
                result["R"] = py::cast(R);
                result["P"] = py::cast(P);
                result["V"] = py::cast(V);
                result["stream"] = py::cast(stream_method);
                result["string"] = py::cast(string_method);
                result["file"] = py::cast(file_method);
                result["user_passwd"] =
                    py::bytes(user_passwd.data(), user_passwd.size());
                result["encryption_key"] =
                    py::bytes(encryption_key.data(), encryption_key.size());
                return result;
            })
        .def_prop_ro(
            "user_password_matched", [](QPDF &q) { return q.userPasswordMatched(); })
        .def_prop_ro(
            "owner_password_matched", [](QPDF &q) { return q.ownerPasswordMatched(); })
        .def("generate_appearance_streams",
            [](QPDF &q) {
                QPDFAcroFormDocumentHelper afdh(q);
                afdh.generateAppearancesIfNeeded();
            })
        .def(
            "flatten_annotations",
            [](QPDF &q, std::string mode) {
                QPDFPageDocumentHelper dh(q);
                auto required = 0;
                auto forbidden = an_invisible | an_hidden;

                if (mode == "screen") {
                    forbidden |= an_no_view;
                } else if (mode == "print") {
                    required |= an_print;
                } else if (mode == "" || mode == "all") {
                    // No op
                } else {
                    throw py::value_error(
                        "Mode must be one of 'all', 'screen', 'print'.");
                }

                dh.flattenAnnotations(required, forbidden);
            },
            py::arg("mode") = "all") // class Pdf
        // A document helper holds a C++ reference to the QPDF. It is returned by
        // value, for which the default policy of a property keeps nothing alive.
        .def_prop_ro(
            "acroform",
            [](QPDF &q) { return QPDFAcroFormDocumentHelper(q); },
            py::keep_alive<0, 1>())
        .def_prop_ro(
            "attachments",
            [](QPDF &q) { return QPDFEmbeddedFileDocumentHelper(q); },
            py::keep_alive<0, 1>())
        // Pdf.lock() is built from these two. They are the lock itself: one
        // returns holding it and the other gives up what its caller holds, so
        // neither can be a call that takes the lock and releases it again.
        .def("_acquire_lock", unlocked([](QPDF &q) {
            auto *m = QpdfRegistry::instance().lookup(&q);
            if (m)
                m->lock();
        }))
        .def("_release_lock", unlocked([](QPDF &q) {
            auto *m = QpdfRegistry::instance().lookup(&q);
            if (m)
                m->unlock();
        }));
}
