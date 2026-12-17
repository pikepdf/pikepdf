# Security policy

pikepdf is maintained by one person in their spare time. This policy is meant
to be realistic about that. Please read it all before you report anything.

This page is about reporting vulnerabilities in pikepdf. For advice on handling
untrusted PDFs, and on the security properties of PDF itself, see
[PDF security](https://pikepdf.readthedocs.io/en/latest/topics/security.html)
in the documentation.

## Supported versions

Only the latest release is supported. Security fixes go into `main` and ship
in the next release. We do not backport fixes to older releases. If you are
stuck on an older version, plan to upgrade.

## Threat model

PDFs are a common attack vector, and pikepdf is often the tool people use to
inspect, repair or clean a suspicious PDF before doing anything riskier, such
as rendering it. We take that role seriously. It also means that **pikepdf
parses untrusted, attacker-controlled data by design**, using C++ code
(pikepdf's own bindings and [libqpdf](https://github.com/qpdf/qpdf)) and
image libraries reached through [Pillow](https://python-pillow.github.io/).

In short, if you process PDFs from untrusted sources:

- **Sandbox it.** Run pikepdf in a separate process with limited privileges,
  memory and time, and no network access. Treat a crash or a timeout as a sign
  that the input is hostile.
- **Expect denial of service.** A small, malformed PDF can cause high memory
  or CPU use, or a crash. qpdf's limits on decompressed stream size are off by
  default; turn them on with `pikepdf.settings.set_qpdf_limits`.
- **Don't write recursive walks.** PDF object graphs can contain cycles. pikepdf
  has many defences against cyclic data, and provides methods that walk the
  graph safely for you. Use them instead of recursing through objects yourself.
- **Pillow's guidance applies.** PDFs contain images, and pikepdf hands image
  data to Pillow. Read Pillow's
  [security handbook](https://pillow.readthedocs.io/en/latest/handbook/security.html).
- **Opening and saving does not sanitize.** pikepdf never runs JavaScript,
  launches actions or renders content, but it also keeps them when it saves.
  Use `pikepdf.sanitize` to remove them, and read its documentation for what
  it can and cannot do.
- **Keep dependencies current.** Our binary wheels bundle libqpdf and the
  libraries it uses. Pillow and lxml bundle their own. Upgrading is usually the
  fix for a vulnerability in any of them.

XML metadata (XMP) is parsed with entity resolution and network access
disabled.

The documentation page linked above covers each of these points in more
detail.

## What to report privately, and what to report publicly

**Report publicly**, as a normal
[GitHub issue](https://github.com/pikepdf/pikepdf/issues), with the PDF
attached if you can:

- crashes, hangs, `RecursionError`, excessive memory or CPU use, or other
  denial of service from a malformed or hostile PDF;
- unexpected Python exceptions;
- anything you are unsure about that is not a memory-safety problem.

These are the issues we see and fix most often. They are welcome, and fixing
them in the open is faster for everyone.

**Report privately** through
[GitHub private vulnerability reporting](https://github.com/pikepdf/pikepdf/security/advisories/new):

- memory corruption in pikepdf's own C++ code (buffer overflows,
  use-after-free and the like) that could plausibly lead to code execution or
  disclosure of memory;
- a way past one of pikepdf's own safeguards, such as the XML hardening or the
  `pikepdf.sanitize` helpers, that defeats its documented purpose;
- any other issue in pikepdf that lets an attacker do something they could
  not already do, under the threat model above.

Do not send sensitive vulnerability details in a public issue, a discussion
or email.

### Bugs in dependencies

Many crashes in pikepdf actually live in a dependency. Please report those to
the project that owns the code:

- libqpdf: [qpdf/qpdf](https://github.com/qpdf/qpdf/security)
- image decoding: [Pillow](https://github.com/python-pillow/Pillow/security)
  or the library it bundles
- XML parsing: [lxml](https://github.com/lxml/lxml)

We will update the bundled versions once upstream publishes a fix. We will
usually not add a workaround in pikepdf for a bug that upstream will fix
soon, but we may if the risk is high and the workaround is simple. If you are
not sure where the bug is, report it to us and we will help route it.

## Before you report

Please read these two short pieces first:

- [It rather involved being on the other side of this airtight hatchway](https://devblogs.microsoft.com/oldnewthing/20060508-22/?p=31283)
- [Vulnerability brocards](https://vulnbrocards.com/brocards/)

The following are **not** vulnerabilities in pikepdf:

- behaviour this policy or our documentation already describes, such as
  denial of service from hostile input, or memory use when limits are off;
- stack exhaustion or infinite loops in your own code that walks the object
  graph recursively;
- an attack that needs the attacker to already control your Python code, the
  arguments you pass to pikepdf, or your environment;
- active content (JavaScript, actions, attachments) surviving an open and save
  that did not ask for it to be removed;
- a bug in a dependency that does not reach pikepdf through normal use;
- output from a scanner, fuzzer or AI tool that you have not confirmed and
  understood yourself.

A good report includes:

- a short description of the problem and why it matters under our threat
  model;
- a minimal reproducer (a PDF and a few lines of Python), tested against the
  latest release or `main`;
- one report per distinct defect.

Showing that memory is corrupted is enough. You do not need to build a
working exploit, and please don't.

## What to expect

This is best effort. There is no service-level agreement. We aim to
acknowledge private reports within two weeks. Confirmed vulnerabilities are
fixed on `main`, released, and published as a GitHub security advisory, with
a CVE where appropriate and credit to the reporter if they want it. Reports
that do not describe a security issue may be closed with a short reply or
moved to a public issue.
