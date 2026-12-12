(docassembly)=

# PDF split, merge, and document assembly

This section discusses working with PDF pages: splitting, merging, copying,
deleting. We're treating pages as a unit, rather than working with the content of
individual pages.

Let’s continue with `fourpages.pdf` from the {ref}`tutorial`.

```{eval-rst}
.. doctest::

    >>> from pikepdf import Pdf

    >>> pdf = Pdf.open('../tests/resources/fourpages.pdf')
```

:::{note}
In some parts of the documentation we skip closing `Pdf` objects for brevity.
In production code, you should open them in a `with` block or explicitly
close them.
:::

(splitpdf)=

## Split a PDF into single page PDFs

All we need are new PDFs to hold the destination pages.

```python
>>> pdf = Pdf.open('../tests/resources/fourpages.pdf')

>>> for n, page in enumerate(pdf.pages):
...     dst = Pdf.new()
...     dst.pages.append(page)
...     dst.save(f'{n:02d}.pdf')
```

:::{note}
This example will transfer data associated with each page, so
that every page stands on its own. It will *not* transfer some metadata
associated with the PDF as a whole, such as the list of bookmarks.
:::

(mergepdf)=

## Merge (concatenate) PDF from several PDFs

In this example, we create an empty `Pdf` which will be the container for all
the others.

If you are looking to combine multiple PDF pages into a single page, see
{ref}`overlays`.

```python
>>> from glob import glob

>>> pdf = Pdf.new()

>>> for file in glob('*.pdf'):
...     src = Pdf.open(file)
...     pdf.pages.extend(src.pages)

>>> pdf.save('merged.pdf')
```

This code sample is enough to merge most PDFs, but there are some things it
does not do that a more sophisticated function might do. One could call
{meth}`pikepdf.Pdf.remove_unreferenced_resources` to remove unreferenced objects
from the pages' `/Resources` dictionaries. It may also be necessary to chose the
most recent version of all source PDFs. Here is a more sophisticated example:

```python
>>> from glob import glob

>>> pdf = Pdf.new()

>>> version = pdf.pdf_version

>>> for file in glob('*.pdf'):
...     src = Pdf.open(file)
...     version = max(version, src.pdf_version)
...     pdf.pages.extend(src.pages)

>>> pdf.remove_unreferenced_resources()

>>> pdf.save('merged.pdf', min_version=version)
```

This improved example would still leave metadata blank. It's up to you
to decide how to combine metadata from multiple PDFs.

(merge-document-structures)=

### Keeping forms, links, layers and bookmarks

A page is not all that a reader sees of it. Interactive form fields, the
targets of internal links, layers and bookmarks are recorded for the document
as a whole, in its catalog, and `pages.extend()` copies only pages. Use
{meth}`pikepdf.Pdf.add_pages_from` to bring these along:

```python
>>> pdf = Pdf.new()

>>> for file in glob('*.pdf'):
...     with Pdf.open(file) as src:
...         result = pdf.add_pages_from(src)

>>> pdf.save('merged.pdf')
```

`add_pages_from` appends all pages of the source, or those selected by
`pages=`, and then carries over what the document holds for them:

- **Form fields** are registered in the destination's `/AcroForm`; see
  {ref}`interactive_forms`.
- **Named destinations** that links on the copied pages go to are added to the
  destination.
- **Layers** (optional content groups) that the copied pages depend on are
  listed in the destination's `/OCProperties`. Without this a viewer ignores
  them, so that content the source hid is shown and the layer list is empty.
  Each layer keeps the default visibility it had in the source, its place and
  nesting in the layer list, and its lock, radio button groups and automatic
  states for viewing, printing and exporting. Layers that only other pages
  of the source use are not carried, and layers already in the destination
  behave as before. Only the source's default configuration is consulted;
  alternate configurations in `/Configs` are not carried.
- **Bookmarks** (outline items) that lead to a copied page are appended to the
  destination's outline and lead to the copy. An item that leads to a page
  that was not copied is dropped, unless an item nested in it is kept, in
  which case it remains as a heading with no destination. Titles, colour,
  bold and italic, and whether an item is open are preserved. Items that run
  an action other than going to a page, such as opening a web link, are
  dropped.

The returned {class}`pikepdf.PageCopyResult` reports what was done, for
example {attr}`~pikepdf.PageCopyResult.layers_added` and
{attr}`~pikepdf.PageCopyResult.outline_items_added`. To copy pages without
their layers or bookmarks, pass `layers='ignore'` or `outlines='ignore'`:

```python
>>> pdf.add_pages_from(src, outlines='ignore')  # we will write our own outline
```

Do not call `add_pages_from` inside a `with pdf.open_outline():` block for the
same `Pdf`, unless you pass `outlines='ignore'`. Leaving the block writes the
outline as it was when the block was entered.

Optional content requires PDF 1.5. If the destination was created by
`Pdf.new()`, save with `min_version` at least that of the sources, as in the
example above.

## Reversing the order of pages

Suppose the file was scanned backwards. We can easily reverse it in
place - maybe it was scanned backwards, a common problem with automatic
document scanners.

```{eval-rst}
.. doctest::

    >>> pdf.pages.reverse()
```

```{eval-rst}
.. doctest::

    >>> pdf
    <pikepdf.Pdf description='../tests/resources/fourpages.pdf'>
```

Pretty nice, isn’t it? But the pages in this file already were in correct
order, so let’s put them back.

```{eval-rst}
.. doctest::

    >>> pdf.pages.reverse()
```

(copyother)=

## Copying pages from other PDFs

Now, let’s add some content from another file. Because `pdf.pages` behaves
like a list, we can use `pages.extend()` on another file's pages.

```{eval-rst}
.. doctest::

    >>> pdf = Pdf.open('../tests/resources/fourpages.pdf')

    >>> appendix = Pdf.open('../tests/resources/sandwich.pdf')

    >>> pdf.pages.extend(appendix.pages)
```

We can use `pages.insert()` to insert into one of more pages into a specific
position, bumping everything else ahead.

Copying pages between `Pdf` objects will create a shallow copy of the source
page within the target `Pdf`, rather than the typical Python behavior of
creating a reference. Therefore modifying `pdf.pages[-1]` will not affect
`appendix.pages[0]`. (Normally, assigning objects between Python lists creates
a reference, so that the two objects are identical, `list[0] is list[1]`.)

```{eval-rst}
.. doctest::

    >>> graph = Pdf.open('../tests/resources/graph.pdf')

    >>> pdf.pages.insert(1, graph.pages[0])

    >>> len(pdf.pages)
    6
```

We can also replace specific pages with assignment (or slicing).

```{eval-rst}
.. doctest::

    >>> congress = Pdf.open('../tests/resources/congress.pdf')

    >>> pdf.pages[2].objgen
    (4, 0)

    >>> pdf.pages[2] = congress.pages[0]

    >>> pdf.pages[2].objgen
    (33, 0)
```

The method above will break any indirect references (such as table of contents
entries and hyperlinks) within `pdf` to `pdf.pages[2]`. Perhaps that is the
behavior you want, if the replacement means those references are no longer
valid. This is shown by the change in {attr}`pikepdf.Object.objgen`.

### Emplacing pages

Perhaps the PDF you are working with has a table of contents or internal hyperlinks,
meaning that there are indirect references to a specific page object. If you
want change the content of a page object while preserving references to it,
use {meth}`pikepdf.Page.emplace` to replace the target page's dictionary
while preserving its indirect references. The default retains the target's
`/Parent`, so it stays in the same page tree.

If you opened a PDF with `inherit_page_attributes=False`, attributes such as
`/Rotate` can still live on a parent rather than the donor page. When the donor
and target have different parents, emplacing the donor won't copy a rotation
it only inherits; the target can still inherit a different rotation. If you
want to carry over those attributes, open the PDF with the default
`inherit_page_attributes=True` to move them onto the pages first.

```{eval-rst}
.. doctest::

    >>> pdf = Pdf.open('../tests/resources/fourpages.pdf')

    >>> congress = Pdf.open('../tests/resources/congress.pdf')

    >>> pdf.pages[2].objgen
    (5, 0)

    >>> pdf.pages.append(congress.pages[0])  # Transfer page to new pdf

    >>> pdf.pages[2].emplace(pdf.pages[-1])

    >>> del pdf.pages[-1]  # Remove donor page

    >>> pdf.pages[2].objgen
    (5, 0)
```

### Reordering pages without breaking links

If a PDF has internal references to pages — table of contents entries,
hyperlinks, or named destinations — you may want to reorder pages while keeping
those references valid. Do this by **removing** a page from `pdf.pages` and
reinserting it at its new position. Because the page is detached from the page
tree before it is reinserted, its identity ({attr}`pikepdf.Object.objgen`) is
preserved, so references continue to point to the same content.

```{eval-rst}
.. doctest::

    >>> pdf = Pdf.open('../tests/resources/fourpages.pdf')

    >>> [page.objgen for page in pdf.pages]
    [(3, 0), (4, 0), (5, 0), (6, 0)]

    >>> moved = pdf.pages[1]

    >>> del pdf.pages[1]

    >>> pdf.pages.insert(2, moved)

    >>> [page.objgen for page in pdf.pages]
    [(3, 0), (5, 0), (4, 0), (6, 0)]
```

The order changed but every page kept its original `objgen`, so any reference to
one of these pages still resolves to the same page.

:::{warning}
Do **not** reorder pages with Python's tuple-swap idiom
(`pdf.pages[1], pdf.pages[2] = pdf.pages[2], pdf.pages[1]`) or with slice
assignment (`pdf.pages[1:3] = pdf.pages[2:0:-1]`). pikepdf cannot tell that
these are intended as a reordering rather than a copy, so it duplicates the
pages, assigns them new `objgen` values, and breaks any references to them.
Always remove a page from `pdf.pages` before reinserting it elsewhere.
:::

## Copying pages within a PDF

As you may have guessed, we can assign pages to copy them within a `Pdf`:

```{eval-rst}
.. doctest::

    >>> pdf = Pdf.open('../tests/resources/fourpages.pdf')

    >>> pdf.pages[3] = pdf.pages[0]  # The last shall be made first
```

As above, copying a page creates a shallow copy rather than a Python object
reference.

Also as above {meth}`pikepdf.Object.emplace` can be used to create a copy that
preserves the functionality of indirect references within the PDF.

## Using counting numbers

Because PDF pages are usually numbered in counting numbers (1, 2, 3…),
pikepdf provides a convenience accessor `.p()` that uses counting
numbers:

```python
>>> pdf.pages.p(1)        # The first page in the document

>>> pdf.pages[0]          # Also the first page in the document

>>> pdf.pages.remove(p=1)   # Remove first page in the document
```

To avoid confusion, the `.p()` accessor does not accept Python slices,
and `.p(0)` raises an exception. It is also not possible to delete using it.

PDFs may define their own numbering scheme or different numberings for
different sections, such as using Roman numerals for an introductory section.
`.pages` does not look up this information.

## Accessing page labels

If a PDF defines custom page labels, such as a typical report with preface material
beginning with Roman numerals (i, ii, iii...), body using Arabic numerals (1, 2, 3...),
and an appendix using some other convention (A-1, A-2, ...), you can look up the
page label as follows:

```python
>>> pdf.pages[1].label
'i'
```

There is currently no API to help with modifying the `pdf.Root.PageLabels` data
structure, which contains the label definitions.

## Pages information from Root

:::{warning}
It's possible to obtain page information through {attr}`pikepdf.Pdf.Root`
object but **not recommended**. (In PDF parlance, this is the `/Root`
object).

The internal consistency of the various `/Page` and `/Pages` is not
guaranteed when accessed in this manner, and in some PDFs the data structure
for these is fairly complex. Use the `.pages` interface instead.
:::
