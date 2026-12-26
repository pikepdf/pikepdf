// SPDX-FileCopyrightText: 2022 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

#include "locked_bindings.h"
#include "object.h"
#include "parsers.h"
#include "pikepdf.h"
#include "qpdf_lock.h"

#include <cctype>
#include <iomanip>
#include <optional>
#include <string>

#include <qpdf/Pipeline.hh>
#include <qpdf/Pl_Buffer.hh>
#include <qpdf/QPDFMatrix.hh>
#include <qpdf/QPDFPageLabelDocumentHelper.hh>
#include <qpdf/QPDFPageObjectHelper.hh>

// Both callers, Page.index and PageList.index, are locked bindings that hold
// the lock of owner.
size_t page_index(QPDF &owner, QPDFObjectHandle page)
{
    if (&owner != page.getOwningQPDF())
        throw py::value_error("Page is not in this Pdf");

    int idx;
    try {
        idx = owner.findPage(page);
    } catch (const QPDFExc &e) {
        if (std::string(e.what()).find("page object not referenced") >= 0)
            throw py::value_error("Page is not consistently registered with Pdf");
        throw e;
    }
    if (idx < 0) {
        // LCOV_EXCL_START
        throw std::logic_error("Page index is negative");
        // LCOV_EXCL_STOP
    }

    return idx;
}

static std::string label_string_from_dict(QPDFObjectHandle label_dict)
{
    auto impl =
        py::module_::import_("pikepdf._cpphelpers").attr("label_from_label_dict");
    py::str result = py::borrow<py::str>(impl(label_dict));
    return py::cast<std::string>(result);
}

// Store a page bounding box such as /MediaBox. Anything that encodes to a PDF
// array of exactly four numbers is accepted, which covers pikepdf.Rectangle,
// pikepdf.Array and a plain list of numbers. qpdf only discovers a malformed box
// when it reads one back -- long after the assignment that caused it -- so
// validate at assignment time instead.
//
// Called from a locked binding, which holds the Pdf of the page and the Pdf of
// the box. A value that could not be encoded at all is not a rectangle either.
static void page_set_box(
    QPDFPageObjectHelper &poh, char const *key, EncodedObject const &value)
{
    if (!value.ok() || !value.get().isRectangle())
        throw py::value_error("object is not a rectangle");

    auto page = poh.getObjectHandle();
    page.replaceKey(key, adopt_into(live_owner(page), value.get()));
}

// The value of a key of the page's dictionary, or nothing if it has no such key.
// Raises if the page is not a dictionary.
static std::optional<QPDFObjectHandle> find_page_key(
    QPDFPageObjectHelper &poh, std::string const &key)
{
    auto page = poh.getObjectHandle();
    if (!page.isDictionary() && !page.isStream())
        return object_get_key_locked(page, key);
    return find_key_locked(page, key);
}

void init_page(py::module_ &m)
{
    // Every binding that reads or writes through a page holds the lock of the
    // page's Pdf: even a getter can make qpdf resolve an indirect object, which
    // updates the document's object cache and moves its input source.
    locked_class_<QPDFPageObjectHelper, QPDFObjectHelper>(
        m, "Page", py::type_slots(pikepdf_gc_slots))
        .def_constructor<QPDFObjectHandle &>()
        .def_init([](QPDFPageObjectHelper &poh) {
            return QPDFPageObjectHelper(poh.getObjectHandle());
        })
        .def(
            "__copy__", [](QPDFPageObjectHelper &poh) { return poh.shallowCopyPage(); })
        .def_prop_ro(
            "_images", [](QPDFPageObjectHelper &poh) { return poh.getImages(); })
        .def_prop_ro("form_xobjects",
            [](QPDFPageObjectHelper &poh) { return poh.getFormXObjects(); })
        .def_prop_rw(
            "mediabox",
            [](QPDFPageObjectHelper &poh) { return poh.getMediaBox(true); },
            [](QPDFPageObjectHelper &poh, EncodedObject const &value) {
                page_set_box(poh, "/MediaBox", value);
            })
        .def_prop_rw(
            "cropbox",
            [](QPDFPageObjectHelper &poh) { return poh.getCropBox(true, false); },
            [](QPDFPageObjectHelper &poh, EncodedObject const &value) {
                page_set_box(poh, "/CropBox", value);
            })
        .def_prop_rw(
            "artbox",
            [](QPDFPageObjectHelper &poh) { return poh.getArtBox(true, false); },
            [](QPDFPageObjectHelper &poh, EncodedObject const &value) {
                page_set_box(poh, "/ArtBox", value);
            })
        .def_prop_rw(
            "bleedbox",
            [](QPDFPageObjectHelper &poh) { return poh.getBleedBox(true, false); },
            [](QPDFPageObjectHelper &poh, EncodedObject const &value) {
                page_set_box(poh, "/BleedBox", value);
            })
        .def_prop_rw(
            "trimbox",
            [](QPDFPageObjectHelper &poh) { return poh.getTrimBox(true, false); },
            [](QPDFPageObjectHelper &poh, EncodedObject const &value) {
                page_set_box(poh, "/TrimBox", value);
            })
        .def(
            "externalize_inline_images",
            [](QPDFPageObjectHelper &poh, size_t min_size = 0, bool shallow = false) {
                return poh.externalizeInlineImages(min_size, shallow);
            },
            py::arg("min_size") = 0,
            py::arg("shallow") = false)
        .def(
            "rotate",
            [](QPDFPageObjectHelper &poh,
                int angle,
                py::args args,
                OpaqueObject relative_kwarg) {
                // 'relative' is tested for truth, whatever it is.
                py::object relative = relative_kwarg.object();
                // TODO(pikepdf 11): drop positional support for 'relative' --
                // remove the py::args parameter and this deprecation shim.
                if (args.size() > 0) {
                    if (args.size() > 1)
                        throw py::type_error(
                            ("rotate() takes at most 2 positional arguments but " +
                                std::to_string(1 + args.size()) + " were given")
                                .c_str());
                    deprecation_warning(
                        "Passing 'relative' as a positional argument to "
                        "Page.rotate() is deprecated; pass it as a keyword "
                        "argument instead, e.g. page.rotate(90, relative=True). "
                        "Positional support will be removed in pikepdf 11.");
                    relative = args[0];
                }
                int truth = PyObject_IsTrue(relative.ptr());
                if (truth < 0)
                    throw py::python_error();
                poh.rotatePage(angle, truth == 1);
            },
            py::arg("angle"),
            py::arg("args"),
            py::kw_only(),
            py::arg("relative") = false)
        .def_prop_rw(
            "rotation",
            [](QPDFPageObjectHelper &poh) -> int {
                // Resolve the effective /Rotate, honoring inheritance from the
                // page tree, and normalize it to [0, 360).
                QPDFObjectHandle rotate_obj = poh.getAttribute("/Rotate", false);
                int rotate = rotate_obj.isInteger() ? rotate_obj.getIntValueAsInt() : 0;
                rotate %= 360;
                if (rotate < 0)
                    rotate += 360;
                return rotate;
            },
            [](QPDFPageObjectHelper &poh, int angle) { poh.rotatePage(angle, false); })
        .def_prop_ro("resources",
            [](QPDFPageObjectHelper &poh) {
                // Checked and created under the Pdf's lock, so that threads
                // which only ask for the dictionary cannot each create one and
                // lose what the others put in theirs.
                auto page = poh.getObjectHandle();
                // The new dictionary is adopted by the page's Pdf, as one
                // assigned from Python would be, so that changes to it take
                // that Pdf's lock.
                if (!page.hasKey("/Resources"))
                    page.replaceKey("/Resources",
                        adopt_into(
                            page.getOwningQPDF(), QPDFObjectHandle::newDictionary()));
                auto resources = page.getKey("/Resources");
                if (!resources.isDictionary())
                    throw py::type_error(
                        "Page /Resources exists but is not a dictionary");
                return resources;
            })
        .def("contents_coalesce",
            [](QPDFPageObjectHelper &poh) { poh.coalesceContentStreams(); })
        .def(
            "_contents_add",
            [](QPDFPageObjectHelper &poh, QPDFObjectHandle &contents, bool prepend) {
                return poh.addPageContents(contents, prepend);
            },
            py::arg("contents"), // LCOV_EXCL_LINE
            py::kw_only(),
            py::arg("prepend") = false)
        .def(
            "_contents_add",
            [](QPDFPageObjectHelper &poh, py::bytes contents, bool prepend) {
                auto q = poh.getObjectHandle().getOwningQPDF();
                if (!q) {
                    // LCOV_EXCL_START
                    throw std::logic_error("QPDFPageObjectHelper not attached to QPDF");
                    // LCOV_EXCL_STOP
                }
                auto stream = QPDFObjectHandle::newStream(q, to_string(contents));
                return poh.addPageContents(stream, prepend);
            },
            py::arg("contents"),
            py::kw_only(),
            py::arg("prepend") = false)
        .def("remove_unreferenced_resources",
            [](QPDFPageObjectHelper &poh) { poh.removeUnreferencedResources(); })
        .def(
            "as_form_xobject",
            [](QPDFPageObjectHelper &poh, bool handle_transformations) {
                return poh.getFormXObjectForPage(handle_transformations);
            },
            py::arg("handle_transformations") = true)
        .def(
            "calc_form_xobject_placement",
            [](QPDFPageObjectHelper &poh,
                QPDFObjectHandle formx,
                QPDFObjectHandle name,
                QPDFObjectHandle::Rectangle rect,
                bool invert_transformations,
                bool allow_shrink,
                bool allow_expand) -> py::bytes {
                auto content = poh.placeFormXObject(formx,
                    name.getName(),
                    rect,
                    invert_transformations,
                    allow_shrink,
                    allow_expand);
                return py::bytes(content.data(), content.size());
            },
            py::arg("formx"), // LCOV_EXCL_LINE
            py::arg("name"),
            py::arg("rect"),
            py::kw_only(), // LCOV_EXCL_LINE
            py::arg("invert_transformations") = true,
            py::arg("allow_shrink") = true,
            py::arg("allow_expand") = false)
        .def(
            "get_matrix_for_form_xobject_placement",
            [](QPDFPageObjectHelper &poh,
                QPDFObjectHandle fo,
                QPDFObjectHandle::Rectangle rect,
                bool invert_transformations,
                bool allow_shrink,
                bool allow_expand) {
                return poh.getMatrixForFormXObjectPlacement(
                    fo, rect, invert_transformations, allow_shrink, allow_expand);
            },
            py::arg("fo"), // LCOV_EXCL_LINE
            py::arg("rect"),
            py::kw_only(),
            py::arg("invert_transformations") = true,
            py::arg("allow_shrink") = true,
            py::arg("allow_expand") = false)
        .def(
            "get_matrix_for_transformations",
            [](QPDFPageObjectHelper &poh, bool invert) {
                return QPDFMatrix(poh.getMatrixForTransformations(invert));
            },
            py::arg("invert") = false)
        .def("flatten_rotation",
            [](QPDFPageObjectHelper &poh) { poh.flattenRotation(); })
        .def(
            "copy_annotations",
            [](QPDFPageObjectHelper &poh,
                QPDFPageObjectHelper &from_page,
                OpaqueObject matrix) {
                // Default the matrix to identity. We use a None default rather
                // than py::arg("matrix") = QPDFMatrix() because the latter would
                // hold a live pikepdf.Matrix in the binding's defaults, which
                // nanobind reports as a leak at interpreter shutdown. A matrix
                // belongs to no Pdf.
                QPDFMatrix cm = matrix.is_none()
                                    ? QPDFMatrix()
                                    : py::cast<QPDFMatrix>(matrix.object());
                poh.copyAnnotations(from_page, cm);
            },
            py::arg("from_page"), // LCOV_EXCL_LINE
            py::arg("matrix") = py::none())
        .def("get_resources",
            [](QPDFPageObjectHelper &poh) -> py::object {
                auto resources = poh.getAttribute("/Resources", false);
                if (!resources.isDictionary())
                    return py::none();
                return py::cast(resources);
            })
        .def(
            "_get_inherited",
            [](QPDFPageObjectHelper &poh, std::string const &key) {
                return poh.getAttribute(key, false);
            },
            py::arg("key"))
        .def_prop_ro("_images_recursive",
            [](QPDFPageObjectHelper &poh) {
                std::map<std::string, QPDFObjectHandle> result;
                poh.forEachImage(true,
                    [&result](QPDFObjectHandle &obj,
                        QPDFObjectHandle &xobj_dict,
                        std::string const &key) { result[key] = obj; });
                return result;
            })
        .def(
            "get_filtered_contents",
            [](QPDFPageObjectHelper &poh,
                QPDFObjectHandle::TokenFilter &tf) -> py::bytes {
                Pl_Buffer pl_buffer("filter_page");
                poh.filterContents(&tf, &pl_buffer);

                // Hold .getBuffer in unique_ptr to ensure it is deleted.
                // qpdf makes a copy and expects us to delete it.
                std::unique_ptr<Buffer> buf(pl_buffer.getBuffer());
                auto data = reinterpret_cast<const char *>(buf->getBuffer());
                auto size = buf->getSize();
                return py::bytes(data, size);
            },
            py::arg("tf") // LCOV_EXCL_LINE
            )
        .def(
            "add_content_token_filter",
            [](QPDFPageObjectHelper &poh,
                std::shared_ptr<QPDFObjectHandle::TokenFilter> tf) {
                // TokenFilters may be processed after the Python objects have gone
                // out of scope, so we need to keep them alive by attaching them to
                // the corresponding QPDF object.
                // Standard py::keep_alive<> won't cut it. We could make this
                // function require a Pdf, or move it to the Pdf.
                auto pyqpdf = py::cast(poh.getObjectHandle().getOwningQPDF());
                auto pytf = py::cast(tf);
                // Keep token filter alive by storing ref on the QPDF object.
                // Pdf has dynamic_attr() so the user could replace
                // _token_filter_refs with a non-list; reset in that case
                // so we don't reinterpret-cast a non-list and segfault.
                py::object existing_refs = py::none();
                if (py::hasattr(pyqpdf, "_token_filter_refs"))
                    existing_refs = pyqpdf.attr("_token_filter_refs");
                if (!py::isinstance<py::list>(existing_refs)) {
                    py::setattr(pyqpdf, "_token_filter_refs", py::list());
                    existing_refs = pyqpdf.attr("_token_filter_refs");
                }
                py::list refs = py::borrow<py::list>(existing_refs);
                refs.append(pytf);

                poh.addContentTokenFilter(tf);
            },
            py::arg("tf"))
        .def(
            "parse_contents",
            [](QPDFPageObjectHelper &poh,
                QPDFObjectHandle::ParserCallbacks &stream_parser) {
                poh.parseContents(&stream_parser);
            },
            py::arg("stream_parser"))
        // The following accessors delegate to the underlying page dictionary
        // (``self.obj``). They were previously implemented in Python via
        // @augments; reimplementing them in C++ avoids the extra Python call
        // frames on these hot paths.
        //
        // They are registered unlocked because they touch no Pdf themselves:
        // each hands its arguments, as given, to the binding of the dictionary
        // or to a property setter of Page, and that binding does the locking.
        // Taking the lock here as well would roughly double the cost of
        // locking on the most used accessors of Page. It would also be wrong
        // for a key or value that belongs to another Pdf: this binding would
        // hold the page's Pdf while the one it calls takes both, and two
        // threads assigning in opposite directions between the same two Pdfs
        // could each end up waiting for the other.
        .def("__getattr__", unlocked([](QPDFPageObjectHelper &poh, py::str name) {
            return py::getattr(py::cast(poh.getObjectHandle()), name);
        }))
        .def("__setattr__",
            unlocked([](QPDFPageObjectHelper &poh, py::str name, py::object value) {
                // Names defined on the Page class itself (properties such as
                // mediabox, methods, etc.) are set on the instance so that
                // property setters fire; everything else maps to a dictionary
                // key on the underlying object.
                py::object self = py::cast(poh);
                if (py::hasattr(self.attr("__class__"), name)) {
                    py::module_::import_("builtins")
                        .attr("object")
                        .attr("__setattr__")(self, name, value);
                } else {
                    py::setattr(py::cast(poh.getObjectHandle()), name, value);
                }
            }),
            py::arg("name"),
            py::arg("value").none())
        .def("__delattr__", unlocked([](QPDFPageObjectHelper &poh, py::str name) {
            py::object self = py::cast(poh);
            if (py::hasattr(self.attr("__class__"), name)) {
                py::module_::import_("builtins")
                    .attr("object")
                    .attr("__delattr__")(self, name);
            } else {
                py::delattr(py::cast(poh.getObjectHandle()), name);
            }
        }))
        .def("__getitem__",
            unlocked([](QPDFPageObjectHelper &poh, py::handle key) -> py::object {
                return py::cast(poh.getObjectHandle())[key];
            }))
        .def("__setitem__",
            unlocked([](QPDFPageObjectHelper &poh, py::handle key, py::handle value) {
                py::cast(poh.getObjectHandle())[key] = value;
            }))
        .def("__delitem__", unlocked([](QPDFPageObjectHelper &poh, py::handle key) {
            py::del(py::cast(poh.getObjectHandle())[key]);
        }))
        .def("__contains__", unlocked([](QPDFPageObjectHelper &poh, py::handle key) {
            py::object obj = py::cast(poh.getObjectHandle());
            int rc = PySequence_Contains(obj.ptr(), key.ptr());
            if (rc < 0)
                throw py::python_error();
            return rc == 1;
        }))
        // The usual kinds of key are looked up here, under the locks of the page
        // and the key, so that a miss does not cost an exception. Any other
        // key is left to the binding of the dictionary, as above.
        .def("get",
            shallow([](QPDFPageObjectHelper &poh,
                        std::string const &key,
                        OpaqueObject const &default_) {
                auto value = find_page_key(poh, key);
                return value ? py::cast(*value) : default_.object();
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def("get",
            shallow([](QPDFPageObjectHelper &poh,
                        QPDFObjectHandle &name,
                        OpaqueObject const &default_) {
                auto value = find_page_key(poh, name.getName());
                return value ? py::cast(*value) : default_.object();
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def("get",
            unlocked([](QPDFPageObjectHelper &poh,
                         py::handle key,
                         py::object default_) -> py::object {
                py::object obj = py::cast(poh.getObjectHandle());
                try {
                    return obj[key];
                } catch (py::python_error &e) {
                    if (e.matches(PyExc_KeyError))
                        return default_;
                    throw; // LCOV_EXCL_LINE
                }
            }),
            py::arg("key"),
            py::arg("default") = py::none())
        .def_prop_ro("index",
            [](QPDFPageObjectHelper &poh) {
                auto this_page = poh.getObjectHandle();
                auto p_owner = this_page.getOwningQPDF();
                if (!p_owner)
                    throw py::value_error("Page is not attached to a Pdf");
                auto &owner = *p_owner;
                return page_index(owner, this_page);
            })
        .def_prop_ro("label", [](QPDFPageObjectHelper &poh) {
            auto this_page = poh.getObjectHandle();
            auto p_owner = this_page.getOwningQPDF();
            if (!p_owner)
                throw py::value_error("Page is not attached to a Pdf");
            auto &owner = *p_owner;
            auto index = page_index(owner, this_page);

            QPDFPageLabelDocumentHelper pldh(owner);
            auto label_dict = pldh.getLabelForPage(index);
            if (label_dict.isNull())
                return std::to_string(index + 1);

            return label_string_from_dict(label_dict);
        });

    // Make Page unhashable. pybind11 made bound types unhashable by default; we
    // explicitly clear __hash__ here to preserve that behavior under nanobind,
    // which otherwise inherits Python's identity-based default hash.
    m.attr("Page").attr("__hash__") = py::none();
}
