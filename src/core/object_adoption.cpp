// SPDX-FileCopyrightText: 2026 James R. Barlow
// SPDX-License-Identifier: MPL-2.0

// Ownership of direct objects.
//
// qpdf records an owning QPDF only on objects it parsed from a file. The
// functions here give objects built in Python the same association when they
// are inserted into a document ("adoption"), release it when they are removed
// ("disconnect"), and keep the owner pointer safe to hand back to qpdf.
// Kept separate from object.cpp because that file is already large and
// slow to compile.

#include "object.h"
#include "pikepdf.h"
#include "qpdf_lock.h"

#include <string>
#include <unordered_set>
#include <utility>
#include <vector>

#include <qpdf/QPDF.hh>
#include <qpdf/QPDFObjectHandle.hh>

// Maximum recursion depth when adopting a tree of direct objects. Direct
// objects form a tree, not a graph, when built through pikepdf, but a
// pathological or hand-built structure should not be able to overflow the
// stack.
static constexpr int ADOPT_MAX_DEPTH = 1000;

static bool is_scalar_object(QPDFObjectHandle const &h)
{
    switch (h.getTypeCode()) {
    case qpdf_object_type_e::ot_null:
    case qpdf_object_type_e::ot_boolean:
    case qpdf_object_type_e::ot_integer:
    case qpdf_object_type_e::ot_real:
    case qpdf_object_type_e::ot_string:
    case qpdf_object_type_e::ot_name:
    case qpdf_object_type_e::ot_operator:
    case qpdf_object_type_e::ot_inlineimage:
        return true;
    default:
        return false;
    }
}

static QPDFObjectHandle adopt_into_impl(QPDF *owner,
    QpdfEntry *entry,
    QPDFObjectHandle value,
    int depth,
    UnownedLockHold &unowned);

// Clear an owning document's pointer from a direct object and every direct
// object below it. Depth-limited for the same reason as adoption.
//
// The caller holds the owner's lock. Once a container's owner is cleared it is
// protected by unowned_mutex() instead, so that is taken first: a thread that
// sees the container unowned must not use it while this one is still working
// on it.
// NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit ADOPT_MAX_DEPTH
static void disconnect_owner_impl(
    QPDFObjectHandle h, QPDF *owner, int depth, UnownedLockHold &unowned)
{
    if (depth > ADOPT_MAX_DEPTH || !h.isInitialized() || h.isIndirect())
        return;
    if (h.getOwningQPDF() != owner)
        return;
    if (!is_scalar_object(h))
        unowned.ensure();
    // Clearing the owner restores the object to the unowned state it had
    // before insertion. The object's value is untouched.
    h.setObjectDescription(nullptr, "");
    if (h.isDictionary()) {
        for (auto const &item : h.ditems())
            disconnect_owner_impl(item.second, owner, depth + 1, unowned);
    } else if (h.isArray()) {
        for (auto const &item : h.aitems())
            disconnect_owner_impl(item, owner, depth + 1, unowned);
    } else if (h.isStream()) {
        disconnect_owner_impl(h.getDict(), owner, depth + 1, unowned); // LCOV_EXCL_LINE
    }
}

// Release a document's claim on an object that has just been removed from that
// document's object graph, so the object can be inserted into another Pdf.
//
// Only direct objects are affected: an indirect object belongs to its document
// whether or not anything references it.
//
// Aliasing edge case: if the same direct object was reachable under two keys,
// removing either one disconnects it, even though the other still refers to
// it. The object's value is unchanged and still readable through the remaining
// reference; only the owner association is lost. Detecting the alias would
// require a full traversal of the document on every deletion.
void disconnect_from_owner(QPDF *owner, QPDFObjectHandle old)
{
    if (!owner || !old.isInitialized() || old.isIndirect())
        return;
    UnownedLockHold unowned;
    disconnect_owner_impl(old, owner, 0, unowned);
}

// Same, for an object being removed from `container`.
void disconnect_detached(QPDFObjectHandle &container, QPDFObjectHandle old)
{
    disconnect_from_owner(live_owner(container), old);
}

// The document that owns this object, or nullptr if it has none.
//
// qpdf records the owning QPDF as a raw pointer. Every QPDF pikepdf creates is
// in QpdfRegistry for the whole of its lifetime, so a pointer that is not in
// the registry belongs to a document that is gone. That should not happen --
// the QPDF deleter disconnects every object pikepdf adopted before the QPDF is
// destroyed -- but the registry check is cheap insurance against handing a
// stale pointer back to qpdf.
//
// Call this instead of QPDFObjectHandle::getOwningQPDF() anywhere the result is
// passed to qpdf or used to answer an ownership question. (QpdfLockGuard is
// already safe: its registry lookup returns nullptr for a dead pointer.)
QPDF *live_owner(QPDFObjectHandle &h)
{
    QPDF *owner = h.getOwningQPDF();
    if (!owner)
        return nullptr;
    if (QpdfRegistry::instance().lookup_entry(owner))
        return owner;
    return nullptr; // LCOV_EXCL_LINE
}

// Adopt the direct children of a container in place: a child that is a scalar
// is replaced by an adopted copy of itself, and a child container is tagged
// and recursed into.
// NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit ADOPT_MAX_DEPTH
static void adopt_children_impl(QPDF *owner,
    QpdfEntry *entry,
    QPDFObjectHandle container,
    int depth,
    UnownedLockHold &unowned)
{
    if (depth > ADOPT_MAX_DEPTH)
        return;
    if (container.isDictionary()) {
        // ditems() iterates without copying the map. Only scalar children are
        // replaced, and that cannot be done while iterating, so collect the
        // replacements and apply them afterwards.
        std::vector<std::pair<std::string, QPDFObjectHandle>> replacements;
        for (auto const &[key, value] : container.ditems()) {
            auto item = value;
            auto adopted = adopt_into_impl(owner, entry, item, depth + 1, unowned);
            if (!adopted.isSameObjectAs(item))
                replacements.emplace_back(key, adopted);
        }
        for (auto const &[key, adopted] : replacements)
            container.replaceKey(key, adopted);
    } else if (container.isArray()) {
        std::vector<std::pair<int, QPDFObjectHandle>> replacements;
        int index = 0;
        for (auto const &value : container.aitems()) {
            auto item = value;
            auto adopted = adopt_into_impl(owner, entry, item, depth + 1, unowned);
            if (!adopted.isSameObjectAs(item))
                replacements.emplace_back(index, adopted);
            ++index;
        }
        for (auto const &[i, adopted] : replacements)
            container.setArrayItem(i, adopted);
    } else if (container.isStream()) {
        // Adopt the stream dictionary's children but leave the dictionary
        // itself untagged: qpdf's QPDF_Stream::setDictDescription only labels
        // a stream dictionary that has no description of its own, and a
        // description is what setObjectDescription() installs.
        adopt_children_impl(owner, entry, container.getDict(), depth + 1, unowned);
    }
}

// NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit ADOPT_MAX_DEPTH
static QPDFObjectHandle adopt_into_impl(QPDF *owner,
    QpdfEntry *entry,
    QPDFObjectHandle value,
    int depth,
    UnownedLockHold &unowned)
{
    if (depth > ADOPT_MAX_DEPTH || !value.isInitialized())
        return value;
    // An indirect object always belongs to a document already.
    if (value.isIndirect())
        return value;
    QPDF *current = live_owner(value);

    // An empty description leaves qpdf's error messages exactly as they were
    // for an object with no description at all; the point of the call is the
    // owning QPDF that it records.
    if (is_scalar_object(value)) {
        if (current == owner)
            return value;
        // Scalars are immutable in pikepdf, and a handle such as a Name held
        // in a module-level constant is often inserted into several documents.
        // Adopt a copy so the caller's object stays unowned and reusable. A
        // scalar read from another document is copied the same way: there is
        // nothing to steal, since the other document keeps its own.
        auto copy = value.shallowCopy();
        copy.setObjectDescription(owner, "");
        if (entry)
            entry->record_adopted(copy.getObj());
        return copy;
    }

    // A container that qpdf already associates with a document (this one or
    // another) is left alone: qpdf raises ForeignObjectError for a container
    // from another Pdf.
    if (current != nullptr)
        return value;

    // Containers are adopted in place: pikepdf callers expect a dictionary or
    // array they assigned into a Pdf to stay aliased with the document. Until
    // now the container was protected by unowned_mutex(), so hold that while
    // its owner changes; the caller holds the new owner's lock.
    unowned.ensure();
    value.setObjectDescription(owner, "");
    if (entry)
        entry->record_adopted(value.getObj());
    adopt_children_impl(owner, entry, value, depth, unowned);
    return value;
}

// Find an object that belongs to a document other than `target` in `value`, or
// in a direct object below it. On success, `path` is where it was found,
// relative to `value`, and `indirect` says what kind of object it is.
//
// Only the direct objects are walked, the same ones adoption visits: the walk
// stops at an indirect object, and at a container `target` already owns, whose
// children were checked when it was inserted. A container built in Python can
// contain itself, so each one is visited once.
// NOLINTNEXTLINE(misc-no-recursion): bounded by depth limit ADOPT_MAX_DEPTH
static bool find_foreign_impl(QPDF *target,
    QPDFObjectHandle value,
    std::string &path,
    bool &indirect,
    int depth,
    UnownedLockHold &unowned,
    std::unordered_set<QPDFObject const *> &visited)
{
    if (depth > ADOPT_MAX_DEPTH || !value.isInitialized())
        return false;
    if (value.isIndirect()) {
        QPDF *owner = live_owner(value);
        indirect = true;
        return owner && owner != target;
    }
    // A scalar from another document is copied when it is adopted.
    if (is_scalar_object(value))
        return false;
    QPDF *owner = live_owner(value);
    if (owner == target)
        return false;
    if (owner) {
        indirect = false;
        return true;
    }
    if (!visited.insert(value.getObj().get()).second)
        return false;
    // A container that belongs to no Pdf is read under unowned_mutex()
    unowned.ensure();
    // Not ditems(), which resolves every indirect value to leave out those
    // that are null: one from another Pdf would be read without its lock.
    if (value.isDictionary()) {
        for (auto const &[key, item] : value.getDictAsMap()) {
            if (find_foreign_impl(
                    target, item, path, indirect, depth + 1, unowned, visited)) {
                path.insert(0, key);
                return true;
            }
        }
    } else if (value.isArray()) {
        int index = 0;
        for (auto const &item : value.aitems()) {
            if (find_foreign_impl(
                    target, item, path, indirect, depth + 1, unowned, visited)) {
                path.insert(0, "[" + std::to_string(index) + "]");
                return true;
            }
            ++index;
        }
    }
    return false;
}

// Raise ForeignObjectError if `value` refers to a document other than `target`,
// the one it is about to be inserted into.
//
// A Dictionary or Array that belongs to no document may hold objects from any
// number of them. Such a value cannot be inserted into a document as it is: the
// objects from elsewhere would make it impossible to save, and would let
// operations on this document reach into another without its lock. qpdf only
// checks the object being inserted, not what it contains, so check before any
// part of the value is adopted or the target changed.
static void refuse_mixed_owners_impl(
    QPDF *target, QPDFObjectHandle value, UnownedLockHold &unowned)
{
    if (!target)
        return;
    std::string path;
    bool indirect = false;
    std::unordered_set<QPDFObject const *> visited;
    if (!find_foreign_impl(target, value, path, indirect, 0, unowned, visited))
        return;
    auto where = path.empty() ? std::string() : " (found at " + path + ")";
    if (indirect)
        throw_foreign_object_error(
            "Attempting to add an object from a different pikepdf.Pdf" + where +
            ". Use pikepdf.copy_foreign to add objects from another file, or "
            "construct a new object.");
    throw_foreign_object_error("This object belongs to another Pdf" + where +
                               ". Remove it from that document first, or make it "
                               "indirect there and use Pdf.copy_foreign().");
}

void refuse_mixed_owners(QPDF *target, QPDFObjectHandle value)
{
    UnownedLockHold unowned;
    refuse_mixed_owners_impl(target, value, unowned);
}

// Give a direct object, and every direct object below it, the same owning
// document as the container it is about to be inserted into, and return the
// handle that should actually be inserted. Raises ForeignObjectError, before
// changing anything, if the object refers to another document.
//
// qpdf only associates a document with objects that it read from that
// document, so an object built in Python (the 42 in ``pdf.Root.Count = 42``,
// or a ``Dictionary(...)`` assigned into a Pdf) would otherwise belong to no
// document at all. Adoption at insertion time is what lets per-document
// settings, such as Pdf.conversion_mode, apply to objects created in the
// current session, and it matches what qpdf does for objects parsed from a
// file.
static QPDFObjectHandle adopt_into_unchecked(
    QPDF *owner, QPDFObjectHandle value, UnownedLockHold &unowned)
{
    if (!owner)
        return value;
    // One registry lookup for the whole subtree.
    auto *entry = QpdfRegistry::instance().lookup_entry(owner);
    return adopt_into_impl(owner, entry, value, 0, unowned);
}

// The check and the adoption share one hold of unowned_mutex(), so that no
// other thread changes the value in between.
QPDFObjectHandle adopt_into(QPDF *owner, QPDFObjectHandle value)
{
    UnownedLockHold unowned;
    refuse_mixed_owners_impl(owner, value, unowned);
    return adopt_into_unchecked(owner, value, unowned);
}

// Adopt the direct children of a container that already has an owner, such as
// an object that was just made indirect or copied from another document.
void adopt_children_into(QPDF *owner, QPDFObjectHandle container)
{
    if (!owner)
        return;
    auto *entry = QpdfRegistry::instance().lookup_entry(owner);
    UnownedLockHold unowned;
    adopt_children_impl(owner, entry, container, 0, unowned);
}

// qpdf builds some values itself and stores them in a document without an
// owner, such as the /Pages /Count it rewrites whenever the page tree changes,
// or the /BBox of a form XObject made from a page. Such values are adopted
// when they are read out of a container that does belong to a document, so
// that per-document settings apply to them. The container's slot is updated
// with the adopted value, so each value is adopted at most once.
//
// Null is skipped: it always converts to None, and qpdf treats storing a null
// in a dictionary as deleting the key.
static bool needs_adoption_on_read(QPDFObjectHandle const &value)
{
    return value.isInitialized() && !value.isIndirect() && !value.isNull() &&
           value.getOwningQPDF() == nullptr;
}

// `holder` supplies the owner; it is the dictionary itself, or the stream
// whose dictionary is `dict`.
QPDFObjectHandle adopt_key_on_read(QPDFObjectHandle holder,
    QPDFObjectHandle dict,
    std::string const &key,
    QPDFObjectHandle value)
{
    if (!needs_adoption_on_read(value))
        return value;
    UnownedLockHold unowned;
    auto adopted = adopt_into_unchecked(live_owner(holder), value, unowned);
    if (!adopted.isSameObjectAs(value))
        dict.replaceKey(key, adopted);
    return adopted;
}

QPDFObjectHandle adopt_item_on_read(
    QPDFObjectHandle array, int index, QPDFObjectHandle value)
{
    if (!needs_adoption_on_read(value))
        return value;
    UnownedLockHold unowned;
    auto adopted = adopt_into_unchecked(live_owner(array), value, unowned);
    if (!adopted.isSameObjectAs(value))
        array.setArrayItem(index, adopted);
    return adopted;
}

// Adopt every child of `container` before its contents are handed out in bulk.
// Most containers have nothing to adopt, so check that cheaply first.
void adopt_children_on_read(QPDFObjectHandle holder, QPDFObjectHandle container)
{
    bool needed = false;
    if (container.isDictionary()) {
        for (auto const &[key, value] : container.ditems()) {
            if (needs_adoption_on_read(value)) {
                needed = true;
                break;
            }
        }
    } else if (container.isArray()) {
        for (auto const &value : container.aitems()) {
            if (needs_adoption_on_read(value)) {
                needed = true;
                break;
            }
        }
    }
    if (needed)
        adopt_children_into(live_owner(holder), container);
}

// Finish promoting a direct object to an indirect object of `owner`.
//
// pikepdf tags an adopted direct object with an empty description, because a
// direct object has no obj/gen to name it with. Once the object is indirect it
// does have one, but qpdf only falls back to its "object N 0" label when the
// object has no description at all, so the empty tag would silently suppress
// the label in every warning about the object. Reinstating qpdf's own template
// restores it. ($OG is expanded to the obj/gen by QPDFObject::getDescription.)
static void adopt_made_indirect(
    QPDF *owner, QPDFObjectHandle indirect, UnownedLockHold &unowned)
{
    if (!owner)
        return; // LCOV_EXCL_LINE
    indirect.setObjectDescription(owner, "object $OG");
    auto *entry = QpdfRegistry::instance().lookup_entry(owner);
    adopt_children_impl(owner, entry, indirect, 0, unowned);
}

// Make a direct object indirect in owner, and adopt it.
//
// qpdf files the handle's shared object under a new object number, which
// turns every handle sharing it indirect, including the caller's. For a
// scalar that would break hashing, since only direct scalars are hashable,
// and would tie a reusable constant such as a module-level Name to one
// document. So, as with adoption, a scalar is made indirect from a copy.
// Containers are made indirect in place, since callers expect the object they
// passed to stay aliased with the document.
QPDFObjectHandle make_direct_indirect(QPDF *owner, QPDFObjectHandle direct)
{
    UnownedLockHold unowned;
    refuse_mixed_owners_impl(owner, direct, unowned);
    auto target = direct;
    if (is_scalar_object(direct)) {
        target = direct.shallowCopy();
        // The copy may carry another document's owner.
        target.setObjectDescription(nullptr, "");
    } else if (!live_owner(direct)) {
        // The container itself becomes an object of owner
        unowned.ensure();
    }
    auto indirect = owner->makeIndirectObject(target);
    adopt_made_indirect(owner, indirect, unowned);
    return indirect;
}

// Raise ForeignObjectError for a direct object that belongs to another Pdf.
//
// qpdf itself only guards indirect objects; a direct object carries its owner
// in a description, and silently retagging it would detach it from the
// document that still references it.
void refuse_to_steal(QPDFObjectHandle &h, QPDF *target)
{
    // A scalar is copied, so the other document keeps its own.
    if (h.isIndirect() || is_scalar_object(h))
        return;
    QPDF *owner = live_owner(h);
    if (owner && owner != target)
        throw_foreign_object_error(
            "This object belongs to another Pdf. Remove it from that document "
            "first, or make it indirect there and use Pdf.copy_foreign().");
}

// Raise ForeignObjectError for an indirect object that belongs to another Pdf.
//
// qpdf makes this check itself when an object is put in a dictionary or an
// array, but not when it is put in a name tree or number tree, where the
// mistake would otherwise go unreported until the Pdf is saved.
void refuse_foreign_indirect(QPDFObjectHandle const &h, QPDF *target)
{
    if (!h.isIndirect())
        return;
    QPDF *owner = h.getOwningQPDF();
    if (owner && owner != target)
        throw_foreign_object_error(
            "Attempting to add an object from a different pikepdf.Pdf. Use "
            "pikepdf.copy_foreign to add objects from another file, or construct "
            "a new object.");
}
