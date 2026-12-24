// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#include "parsers.h"
#include "locked_bindings.h"
#include "pikepdf.h"

#include <cmath>
#include <locale>
#include <optional>
#include <sstream>
#include <string_view>
#include <unordered_map>

#include <nanobind/stl/optional.h>

#include "numeric-inl.h"

void PyParserCallbacks::handleObject(QPDFObjectHandle obj, size_t offset, size_t length)
{
    NB_OVERRIDE_NAME("handle_object", handleObject, obj, offset, length);
}

void PyParserCallbacks::handleEOF()
{
    NB_OVERRIDE_PURE_NAME("handle_eof", handleEOF);
}

// NOLINTNEXTLINE(misc-no-recursion): bounded by StackGuard
static void check_operand(QPDFObjectHandle obj)
{
    StackGuard sg(" check_operand");
    switch (obj.getTypeCode()) {
    case qpdf_object_type_e::ot_null:
    case qpdf_object_type_e::ot_boolean:
    case qpdf_object_type_e::ot_integer:
    case qpdf_object_type_e::ot_real:
    case qpdf_object_type_e::ot_name:
    case qpdf_object_type_e::ot_string:
    case qpdf_object_type_e::ot_inlineimage:
        break;
    case qpdf_object_type_e::ot_array: {
        if (obj.isIndirect()) {
            throw py::type_error(
                "Indirect arrays are not allowed in content stream instructions");
        }
        for (auto &inner : obj.aitems()) {
            check_operand(inner);
        }
        break;
    }
    case qpdf_object_type_e::ot_dictionary: {
        if (obj.isIndirect()) {
            throw py::type_error(
                "Indirect dictionaries are not allowed in content stream instructions");
        }
        for (auto &kv : obj.ditems()) {
            check_operand(kv.second);
        }
        break;
    }
    default: {
        throw py::type_error("Only scalar types, arrays, and dictionaries are allowed "
                             "in content streams.");
    }
    }
}

static void check_objects_in_operands(std::vector<QPDFObjectHandle> &operands)
{
    for (QPDFObjectHandle &obj : operands) {
        check_operand(obj);
    }
}

ContentStreamInstruction::ContentStreamInstruction(
    ObjectList operands, QPDFObjectHandle operator_)
    : operands(operands), operator_(operator_)
{
    if (!operator_.isOperator())
        throw py::type_error("operator parameter must be a pikepdf.Operator");
    check_objects_in_operands(operands);
}

static QPDF *first_owner(ObjectList const &objects)
{
    for (auto const &object : objects) {
        if (auto *owner = object.getOwningQPDF())
            return owner;
    }
    return nullptr;
}

QPDF *ContentStreamInstruction::owner() const
{
    if (auto *owner = operator_.getOwningQPDF())
        return owner;
    return first_owner(operands);
}

void append_unparsed(std::string &out, ContentStreamInstruction &csi)
{
    for (QPDFObjectHandle &obj : csi.operands) {
        out += obj.unparse();
        out += ' ';
    }
    out += csi.operator_.unparse();
}

QPDF *ContentStreamInlineImage::owner() const
{
    if (auto *owner = resources.getOwningQPDF())
        return owner;
    if (auto *owner = image_data.getOwningQPDF())
        return owner;
    return first_owner(image_metadata);
}

py::object ContentStreamInlineImage::get_inline_image() const
{
    auto PdfInlineImage = py::module_::import_("pikepdf").attr("PdfInlineImage");
    auto kwargs = py::dict();
    kwargs["image_data"] = image_data;
    kwargs["image_object"] = image_metadata;
    if (resources.isInitialized() && !resources.isNull())
        kwargs["resources"] = resources;
    auto iimage = PdfInlineImage(**kwargs);
    return iimage;
}

py::list ContentStreamInlineImage::get_operands() const
{
    auto list = py::list();
    list.append(get_inline_image());
    return list;
}

QPDFObjectHandle ContentStreamInlineImage::get_operator() const
{
    return QPDFObjectHandle::newOperator("INLINE IMAGE");
}

void append_unparsed(std::string &out, ContentStreamInlineImage &csii)
{
    py::bytes ii_bytes =
        py::borrow<py::bytes>(csii.get_inline_image().attr("unparse")());

    out += to_string(ii_bytes);
}

void InstructionGrouper::handleObject(QPDFObjectHandle obj)
{
    if (obj.getTypeCode() != qpdf_object_type_e::ot_operator) {
        tokens_.push_back(obj);
        return;
    }
    std::string op = obj.getOperatorValue();
    if (!accepts(op)) {
        tokens_.clear();
        return;
    }
    if (op == "BI") {
        parsing_inline_image_ = true;
    } else if (parsing_inline_image_) {
        if (op == "ID") {
            inline_metadata_ = tokens_;
        } else if (op == "EI") {
            // qpdf delivers every operator of a damaged stream, so EI can
            // arrive without the inline image token it would normally follow.
            // Whatever followed BI is dropped, so warn: the PDF/A checker must
            // not pass a stream when it has not seen all the instructions.
            if (!tokens_.empty() &&
                tokens_.front().getTypeCode() == qpdf_object_type_e::ot_inlineimage) {
                handle_inline_image(ContentStreamInlineImage(
                    inline_metadata_, tokens_.front(), resources_));
            } else {
                warning_ = "Malformed inline image";
            }
            inline_metadata_ = ObjectList();
            parsing_inline_image_ = false;
        }
    } else {
        handle_instruction(tokens_, obj, op);
    }
    tokens_.clear();
}

void InstructionGrouper::handleEOF()
{
    // If EI is not accepted, an inline image never appears to end
    bool unterminated_image = parsing_inline_image_ && accepts("EI");
    if (!tokens_.empty() || unterminated_image)
        warning_ = "Unexpected end of stream";
}

OperandGrouper::OperandGrouper(const std::string &operators, QPDFObjectHandle resources)
    : InstructionGrouper(resources)
{
    std::istringstream f(operators);
    f.imbue(std::locale::classic());
    std::string s;
    while (std::getline(f, s, ' ')) {
        whitelist_.insert(s);
    }
}

bool OperandGrouper::accepts(std::string const &op) const
{
    if (whitelist_.empty())
        return true;
    // We have token with multiple stack push/pops
    if (op[0] == 'q' || op[0] == 'Q')
        return whitelist_.count("q") != 0 || whitelist_.count("Q") != 0;
    return whitelist_.count(op) != 0;
}

void OperandGrouper::handle_instruction(
    ObjectList &operands, QPDFObjectHandle const &operator_, std::string const &op)
{
    instructions_.append(ContentStreamInstruction(operands, operator_));
}

void OperandGrouper::handle_inline_image(ContentStreamInlineImage csii)
{
    instructions_.append(std::move(csii));
}

py::list OperandGrouper::getInstructions() const
{
    return instructions_;
}

namespace {

// Holds the lock of one Pdf at a time, for a loop over objects that nearly
// always belong to the same Pdf: asking for the Pdf already held costs a
// comparison. Asking for another releases the first, so two are never held
// and no order between them arises.
class InstructionOwnerLock {
public:
    void hold(QPDF *owner)
    {
        if (!owner) {
            // As QpdfLockGuard does for an object that has no owner
            QpdfRegistry::instance().wait_for_teardown();
            return;
        }
        if (owner == held_)
            return;
        release();
        guard_.emplace(owner);
        held_ = owner;
    }

    void release()
    {
        guard_.reset();
        held_ = nullptr;
    }

private:
    std::optional<QpdfLockGuard> guard_;
    QPDF *held_ = nullptr;
};

} // namespace

// The instructions are only known as the iterable yields them, so a binding
// cannot lock their Pdfs in advance, and this function locks for itself.
py::bytes unparse_content_stream(py::iterable contentstream)
{
    uint n = 0;
    std::string out;
    const char *delim = "";
    InstructionOwnerLock lock;
    // Stepping through a list or tuple runs no Python code, so the lock can
    // stay held from one instruction to the next. Any other iterable is
    // stepped with no lock held.
    const bool keep_lock =
        PyList_Check(contentstream.ptr()) || PyTuple_Check(contentstream.ptr());
    struct ReleaseAtEnd {
        ReleaseAtEnd(InstructionOwnerLock &lock, bool keep) : lock(lock), keep(keep) {}
        ReleaseAtEnd(const ReleaseAtEnd &) = delete;
        ReleaseAtEnd &operator=(const ReleaseAtEnd &) = delete;
        InstructionOwnerLock &lock;
        bool keep;
        ~ReleaseAtEnd()
        {
            if (!keep)
                lock.release();
        }
    };

    for (const auto &item : contentstream) {
        ReleaseAtEnd release_at_end{lock, keep_lock};

        // First iteration: print nothing
        // All others: print "\n" to delimit previous
        // Result is no leading or trailing delimiter
        out += delim;
        delim = "\n";

        if (py::isinstance<ContentStreamInstruction>(item)) {
            auto &csi = py::cast<ContentStreamInstruction &>(item);
            lock.hold(csi.owner());
            append_unparsed(out, csi);
            continue;
        }

        if (py::isinstance<ContentStreamInlineImage>(item)) {
            auto &csii = py::cast<ContentStreamInlineImage &>(item);
            lock.hold(csii.owner());
            append_unparsed(out, csii);
            continue;
        }

        // Fallback: instruction is some combination of Python iterables.
        // Destructure and convert to C++ types. Use py::object so we accept
        // both lists and tuples (and any sequence with __getitem__).
        py::object operands_op = py::borrow<py::object>(item);
        Py_ssize_t op_size = PyObject_Length(operands_op.ptr());
        if (op_size < 0) {
            throw py::python_error();
        }

        if ((size_t)op_size != 2) {
            throw py::value_error(
                ("Wrong number of operands at content stream instruction " +
                    std::to_string(n) + "; expected 2")
                    .c_str());
        }

        auto operator_ = operands_op[1];

        QPDFObjectHandle op;
        if (py::isinstance<py::str>(operator_)) {
            auto s = py::cast<std::string>(operator_);
            op = QPDFObjectHandle::newOperator(s.c_str());
        } else if (py::isinstance<py::bytes>(operator_)) {
            auto s = to_string(operator_);
            op = QPDFObjectHandle::newOperator(s.c_str());
        } else {
            op = py::cast<QPDFObjectHandle>(operator_);
            lock.hold(op.getOwningQPDF());
            if (!op.isOperator()) {
                throw py::type_error(
                    ("At content stream instruction " + std::to_string(n) +
                        ", the operator is not of type pikepdf.Operator, bytes "
                        "or str")
                        .c_str());
            }
        }

        if (op.getOperatorValue() == std::string("INLINE IMAGE")) {
            py::object operands_obj = py::borrow<py::object>(operands_op[0]);
            py::object iimage =
                py::borrow<py::object>(operands_obj.attr("__getitem__")(0));
            py::handle PdfInlineImage =
                py::module_::import_("pikepdf").attr("PdfInlineImage");
            if (!py::isinstance(iimage, PdfInlineImage)) {
                throw py::value_error(
                    ("Expected PdfInlineImage as operand for instruction " +
                        std::to_string(n))
                        .c_str());
            }
            py::bytes iimage_unparsed_bytes =
                py::borrow<py::bytes>(iimage.attr("unparse")());
            out += to_string(iimage_unparsed_bytes);
        } else {
            py::object operands_obj = py::borrow<py::object>(operands_op[0]);
            for (auto operand : operands_obj) {
                QPDFObjectHandle obj = objecthandle_encode(operand);
                lock.hold(obj.getOwningQPDF());
                out += obj.unparse();
                out += ' ';
            }
            out += op.unparse();
        }

        n++;
    }
    return py::bytes(out.data(), out.size());
}

// ---------------------------------------------------------------------------
// Content stream checks for pikepdf.pdfa
// ---------------------------------------------------------------------------

namespace {

// The implementation limits of PDF/A that content stream operands must respect
// (pikepdf.pdfa._limits). The checks here are conservative: an operand they
// cannot show is within every limit is handed to Python, which decides and
// words the finding.
struct OperandLimits {
    long long min_integer;
    long long max_integer;
    double max_real;
    double min_real; // 0 if there is no lower limit on nonzero reals
    size_t max_string;
    size_t max_name;
    std::optional<size_t> max_array;
    std::optional<size_t> max_dict;
    int max_nesting;

    // A real is compared through its double value, with a margin wide enough
    // for any rounding in converting the token text.
    bool real_within(std::string const &text) const
    {
        auto value = parse_double(trimmed(text));
        if (!value)
            return false; // not a finite double: let Python compare it exactly
        double magnitude = std::fabs(*value);
        if (magnitude >= max_real * (1.0 - 1e-9))
            return false;
        if (min_real > 0.0) {
            if (magnitude == 0.0)
                return text.find_first_of("123456789") == std::string::npos;
            if (magnitude <= min_real * (1.0 + 1e-9))
                return false;
        }
        return true;
    }

    // NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit max_nesting
    bool within(QPDFObjectHandle &obj, int depth) const
    {
        if (depth > max_nesting)
            return false;
        switch (obj.getTypeCode()) {
        case qpdf_object_type_e::ot_null:
        case qpdf_object_type_e::ot_boolean:
            return true;
        case qpdf_object_type_e::ot_integer: {
            auto value = obj.getIntValue();
            return min_integer <= value && value <= max_integer;
        }
        case qpdf_object_type_e::ot_real:
            return real_within(obj.getRealValue());
        case qpdf_object_type_e::ot_string:
            return obj.getStringValue().size() <= max_string;
        case qpdf_object_type_e::ot_name:
            return obj.getName().size() - 1 <= max_name;
        case qpdf_object_type_e::ot_array: {
            if (obj.isIndirect())
                return false;
            if (max_array && obj.getArrayNItems() > (int)*max_array)
                return false;
            for (auto &item : obj.aitems()) {
                if (!within(item, depth + 1))
                    return false;
            }
            return true;
        }
        case qpdf_object_type_e::ot_dictionary: {
            if (obj.isIndirect())
                return false;
            // The entries Python's items() gives, including null values
            auto entries = obj.getDictAsMap();
            if (max_dict && entries.size() > *max_dict)
                return false;
            for (auto &[key, value] : entries) {
                if (key.size() - 1 > max_name)
                    return false;
                if (!within(value, depth + 1))
                    return false;
            }
            return true;
        }
        default:
            return false;
        }
    }
};

} // namespace

static py::str latin1_str(std::string const &s)
{
    PyObject *str = PyUnicode_DecodeLatin1(s.data(), (Py_ssize_t)s.size(), nullptr);
    if (!str)
        throw py::python_error();
    return py::steal<py::str>(str);
}

// Operand signatures of pikepdf.pdfa._content.OPERATORS: n number, i
// integer, N name, s string, a array, D dictionary or name.
static bool operand_matches(char kind, QPDFObjectHandle &operand)
{
    switch (kind) {
    case 'n':
        return operand.isInteger() || operand.isReal();
    case 'i':
        return operand.isInteger();
    case 'N':
        return operand.isName();
    case 's':
        return operand.isString();
    case 'a':
        return operand.isArray();
    case 'D':
        return operand.isName() || operand.isDictionary();
    default:
        return false;
    }
}

static bool operands_match(std::string const &signature, ObjectList &operands)
{
    if (operands.size() != signature.size())
        return false;
    for (size_t i = 0; i < signature.size(); i++) {
        if (!operand_matches(signature[i], operands[i]))
            return false;
    }
    return true;
}

namespace {

// The operator table and limits that pikepdf.pdfa checks content with; see
// the _ContentChecker stub for the events that check() returns.
class ContentChecker {
public:
    struct Operator {
        std::string signature;
        py::str name;
        // Whether a handler exists, and whether it reads the operands
        bool handled = false;
        bool handler_reads_operands = false;
    };

    ContentChecker(py::dict signatures, py::dict handlers, OperandLimits limits)
        : limits(limits)
    {
        for (auto [key, value] : signatures) {
            auto name = py::borrow<py::str>(key);
            operators[py::cast<std::string>(name)] =
                Operator{py::cast<std::string>(value), name};
        }
        for (auto [key, value] : handlers) {
            auto it = operators.find(py::cast<std::string>(key));
            if (it == operators.end())
                throw py::value_error("handler for an operator not in the table");
            it->second.handled = true;
            it->second.handler_reads_operands = py::cast<bool>(value);
        }
    }

    std::pair<py::list, size_t> check(QPDFObjectHandle &stream) const;

    std::unordered_map<std::string, Operator> operators;
    OperandLimits limits;
};

// Groups a content stream into instructions exactly as OperandGrouper does
// (so parse errors and warnings are the same as parse_content_stream's), and
// checks each instruction as it is completed.
class ContentCheckCallbacks : public InstructionGrouper {
public:
    ContentCheckCallbacks(ContentChecker const &checker, QPDFObjectHandle resources)
        : InstructionGrouper(resources), checker_(checker)
    {
    }

    py::list events;
    size_t count = 0;

protected:
    void handle_instruction(ObjectList &operands,
        QPDFObjectHandle const &operator_,
        std::string const &op) override
    {
        check_objects_in_operands(operands);
        check_instruction(operands, op);
        count++;
    }

    void handle_inline_image(ContentStreamInlineImage csii) override
    {
        events.append(py::make_tuple("inline", count, py::cast(std::move(csii))));
        count++;
    }

private:
    static py::list operand_list(ObjectList const &operands)
    {
        py::list result;
        for (auto const &operand : operands)
            result.append(py::cast(operand));
        return result;
    }

    void check_instruction(ObjectList &operands, std::string const &op)
    {
        for (auto &operand : operands) {
            if (!checker_.limits.within(operand, 0))
                events.append(py::make_tuple("limits", count, py::cast(operand)));
        }
        auto it = checker_.operators.find(op);
        if (it == checker_.operators.end()) {
            events.append(py::make_tuple("undefined", count, latin1_str(op)));
            return;
        }
        auto const &entry = it->second;
        if (entry.signature != "*" && !operands_match(entry.signature, operands)) {
            events.append(
                py::make_tuple("operands", count, entry.name, operand_list(operands)));
            return;
        }
        if (entry.handled) {
            events.append(py::make_tuple("op",
                count,
                entry.name,
                entry.handler_reads_operands ? operand_list(operands) : py::list()));
        }
    }

    ContentChecker const &checker_;
};

} // namespace

// The operator table and the limits are copied in when a checker is made, so
// it holds nothing of any Pdf.
template <>
struct LockOwner<ContentChecker> : NoLock {};

// Bound directly, as a locked binding: the Pdf of the stream is held.
std::pair<py::list, size_t> ContentChecker::check(QPDFObjectHandle &stream) const
{
    QPDFObjectHandle resources;
    if (stream.isStream())
        resources = stream.getDict().getKey("/Resources");
    ContentCheckCallbacks callbacks(*this, resources);
    QPDFObjectHandle::parseContentStream(stream, &callbacks);
    auto warning = callbacks.getWarning();
    if (!warning.empty())
        python_warning(warning.c_str());
    return {callbacks.events, callbacks.count};
}

// Port of the raw content scan of pikepdf.pdfa: see the _scan_raw_content
// stub. Tokenizes just enough to find hex strings, skipping literal strings,
// comments and inline image data.
static constexpr std::string_view RAW_WHITESPACE{"\0\t\n\x0c\r ", 6};

namespace {

// A problem the raw scan reports: the PDF/A clause, or "inline-image" for
// inline image data it cannot delimit, and a description.
struct RawContentProblem {
    char const *clause;
    char const *message;
};

} // namespace

static constexpr RawContentProblem HEX_ODD_DIGITS{
    "6.1.6-1", "hex string has an odd number of digits"};
static constexpr RawContentProblem HEX_NOT_HEX{
    "6.1.6-2", "hex string contains non-hex characters"};
static constexpr RawContentProblem INLINE_IMAGE_UNDELIMITED{
    "inline-image", "inline image data cannot be delimited"};

static void append_problem(py::list &problems, RawContentProblem const &problem)
{
    problems.append(py::make_tuple(problem.clause, problem.message));
}

static bool is_raw_whitespace(char c)
{
    return RAW_WHITESPACE.find(c) != std::string_view::npos;
}

static size_t skip_literal_string(std::string_view data, size_t pos)
{
    int depth = 0;
    while (pos < data.size()) {
        char c = data[pos++];
        if (c == '\\') {
            pos++;
        } else if (c == '(') {
            depth++;
        } else if (c == ')') {
            if (--depth == 0)
                return pos;
        }
    }
    return data.size();
}

static RawContentProblem const *hex_string_problem(std::string_view body)
{
    size_t digits = 0;
    for (char c : body) {
        if (is_raw_whitespace(c))
            continue;
        if (!std::isxdigit(static_cast<unsigned char>(c)))
            return &HEX_NOT_HEX;
        digits++;
    }
    return digits % 2 ? &HEX_ODD_DIGITS : nullptr;
}

static bool starts_inline_image_data(std::string_view data, size_t pos)
{
    if (data.compare(pos, 2, "ID") != 0)
        return false;
    if (pos > 0) {
        char before = data[pos - 1];
        if (!is_raw_whitespace(before) &&
            std::string_view(")]>}").find(before) == std::string_view::npos)
            return false;
    }
    return pos + 2 == data.size() || is_raw_whitespace(data[pos + 2]);
}

static py::list scan_raw_content(py::bytes data_bytes, std::vector<py::bytes> images)
{
    std::string_view data(data_bytes.c_str(), data_bytes.size());
    py::list problems;
    size_t image = 0;
    size_t pos = 0;
    while (pos < data.size()) {
        char c = data[pos];
        if (c == '(') {
            pos = skip_literal_string(data, pos);
        } else if (c == '%') {
            auto eol = data.find_first_of("\r\n", pos + 1);
            pos = eol == std::string_view::npos ? data.size() : eol + 1;
        } else if (c == '<' && pos + 1 < data.size() && data[pos + 1] == '<') {
            pos += 2;
        } else if (c == '<') {
            auto end = data.find('>', pos + 1);
            if (end == std::string_view::npos)
                end = data.size();
            auto problem = hex_string_problem(data.substr(pos + 1, end - pos - 1));
            if (problem != nullptr)
                append_problem(problems, *problem);
            pos = end + 1;
        } else if (c == 'I' && starts_inline_image_data(data, pos)) {
            // The data begins after the whitespace byte that follows ID
            size_t start = pos + 3;
            if (image == images.size()) {
                append_problem(problems, INLINE_IMAGE_UNDELIMITED);
                return problems;
            }
            std::string_view expected(images[image].c_str(), images[image].size());
            image++;
            bool matches = start <= data.size()
                               ? data.substr(start, expected.size()) == expected
                               : expected.empty();
            if (!matches) {
                append_problem(problems, INLINE_IMAGE_UNDELIMITED);
                return problems;
            }
            pos = start + expected.size();
        } else {
            pos++;
        }
    }
    if (image < images.size())
        append_problem(problems, INLINE_IMAGE_UNDELIMITED);
    return problems;
}

namespace {

// The operands given to the constructor of ContentStreamInstruction: any
// iterable of values that encode to PDF objects.
//
// As with EncodedObject, the type caster does the conversion. Python code that
// the iterable runs is then not run under a lock, and the Pdf that the
// operands belong to is known by the time the locks are taken, so that the
// constructor examines them with that Pdf held.
class EncodedOperands {
public:
    EncodedOperands() = default;
    explicit EncodedOperands(py::iterable const &operands)
    {
        try {
            for (const auto &item : operands)
                items_.emplace_back(objecthandle_encode(item));
        } catch (...) {
            error_ = std::current_exception();
        }
    }

    // Raises whatever iterating or encoding raised
    ObjectList const &get() const
    {
        if (error_)
            std::rethrow_exception(error_);
        return items_;
    }

    QPDF *owner() const { return error_ ? nullptr : first_owner(items_); }

private:
    ObjectList items_;
    std::exception_ptr error_;
};

} // namespace

template <>
struct LockOwner<EncodedOperands> {
    static constexpr bool declared = true;
    static constexpr bool locks = true;
    static QPDF *of(EncodedOperands const &operands) { return operands.owner(); }
};

namespace nanobind {
namespace detail {
template <>
struct type_caster<EncodedOperands> {
    NB_TYPE_CASTER(EncodedOperands, const_name("collections.abc.Iterable"))

    bool from_python(handle src, uint8_t, cleanup_list *) noexcept
    {
        if (!isinstance<iterable>(src))
            return false;
        value = EncodedOperands(borrow<iterable>(src));
        return true;
    }
};
} // namespace detail
} // namespace nanobind

void init_parsers(py::module_ &m)
{
    locked_class_<ContentChecker>(
        m, "_ContentChecker", py::type_slots(pikepdf_gc_slots))
        .def_init(
            [](py::dict operators,
                py::dict handlers,
                long long min_integer,
                long long max_integer,
                double max_real,
                double min_real,
                size_t max_string,
                size_t max_name,
                std::optional<size_t> max_array,
                std::optional<size_t> max_dict,
                int max_nesting) {
                return ContentChecker(operators,
                    handlers,
                    OperandLimits{min_integer,
                        max_integer,
                        max_real,
                        min_real,
                        max_string,
                        max_name,
                        max_array,
                        max_dict,
                        max_nesting});
            },
            py::arg("operators"),
            py::arg("handlers"),
            py::kw_only(),
            py::arg("min_integer"),
            py::arg("max_integer"),
            py::arg("max_real"),
            py::arg("min_real"),
            py::arg("max_string"),
            py::arg("max_name"),
            py::arg("max_array").none(),
            py::arg("max_dict").none(),
            py::arg("max_nesting"))
        .def("check", &ContentChecker::check, py::arg("stream"));
    // Scans bytes; no Pdf is involved, so nothing is locked.
    locked_module_(m).def("_scan_raw_content",
        &scan_raw_content,
        py::arg("data"),
        py::arg("inline_images"));

    locked_class_<ContentStreamInstruction>(
        m, "ContentStreamInstruction", py::type_slots(pikepdf_gc_slots))
        .def_constructor<const ContentStreamInstruction &>()
        .def_init([](EncodedOperands const &operands, QPDFObjectHandle operator_) {
            return ContentStreamInstruction(operands.get(), operator_);
        })
        // The four accessors that follow hand out the handles an instruction
        // holds, without reading the objects, so they touch no Pdf and are
        // registered unlocked: a loop over parsed instructions calls them for
        // every one. The Pdf is locked where a handle is converted to Python,
        // by the type caster.
        .def_prop_ro("operator",
            unlocked([](ContentStreamInstruction &csi) { return csi.operator_; }))
        .def_prop_ro("operands",
            unlocked([](ContentStreamInstruction &csi) { return csi.operands; }))
        .def("__getitem__", unlocked([](ContentStreamInstruction &csi, int index) {
            if (index == 0 || index == -2)
                return py::cast(csi.operands);
            else if (index == 1 || index == -1)
                return py::cast(csi.operator_);
            throw py::index_error(
                (std::string("Invalid index ") + std::to_string(index)).c_str());
        }))
        .def("__len__", unlocked([](ContentStreamInstruction &csi) { return 2; }))
        .def("__repr__", [](ContentStreamInstruction &csi) {
            return "pikepdf.ContentStreamInstruction(" +
                   py::cast<std::string>(py::repr(py::cast(csi.operands))) + ", " +
                   objecthandle_repr(csi.operator_) + ")";
        });

    locked_class_<ContentStreamInlineImage>(
        m, "ContentStreamInlineImage", py::type_slots(pikepdf_gc_slots))
        .def_constructor<const ContentStreamInlineImage &>()
        .def_init([](OpaqueObject iimage) {
            // A pikepdf.PdfInlineImage, which is a Python class, known here
            // by the two attributes read from it. What they hold are direct
            // objects taken from a content stream.
            auto image_object =
                py::cast<ObjectList>(iimage.object().attr("_image_object"));
            auto data = py::cast<QPDFObjectHandle>(iimage.object().attr("_data"));

            return ContentStreamInlineImage(image_object, data);
        })
        .def_prop_ro("operator",
            [](ContentStreamInlineImage &csii) {
                return QPDFObjectHandle::newOperator("INLINE IMAGE");
            })
        .def_prop_ro("operands",
            [](ContentStreamInlineImage &csii) { return csii.get_operands(); })
        .def("__getitem__",
            [](ContentStreamInlineImage &csii, int index) -> py::object {
                if (index == 0 || index == -2)
                    return csii.get_operands();
                else if (index == 1 || index == -1)
                    return py::cast(csii.get_operator());
                throw py::index_error(
                    (std::string("Invalid index ") + std::to_string(index)).c_str());
            })
        .def("__len__", [](ContentStreamInlineImage &csii) { return 2; })
        .def_prop_ro("iimage",
            [](ContentStreamInlineImage &csii) { return csii.get_inline_image(); })
        .def("__repr__", [](ContentStreamInlineImage &csii) {
            return "<pikepdf.ContentStreamInlineImage([" +
                   py::cast<std::string>(py::repr(csii.get_inline_image())) +
                   "], pikepdf.Operator('INLINE IMAGE'))>";
        });
}