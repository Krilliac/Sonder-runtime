"""Pure domain rules for multi-file Sonder projects (schema ``sonder-project/1``).

Stdlib only; no I/O. Modules: ``paths`` (path rules), ``content`` (sniffing, ``content_hash``),
``exe_rules`` (``argv[0]`` policy), ``manifest`` (schema, limits, ``ACCOUNT_PROJECT_TOOLS``),
``browser_refs`` (HTML/CSS/ESM references), ``verification`` (statuses), ``play_plan`` (launch plan).
Design: ``wf/design-projects-2026-11-30.md``. Import the submodules directly.
"""
