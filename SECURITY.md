# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Report them privately
through GitHub's *Report a vulnerability* button on the repository's
[Security tab](https://github.com/The-Turkish-Commons/source-discovery/security/advisories/new).
Include the affected version, a description, steps to reproduce and the impact you
expect. We aim to acknowledge reports within a week and to publish a fix and an advisory
as soon as one is available.

## Supported versions

Security fixes are made for the latest release.

## Scope

Source Discovery fetches and parses untrusted content from the internet and loads
user-supplied profiles. Of particular interest are:

* ways for a remote site to make the engine reach private networks or cloud metadata
  services, bypass robots.txt, size or rate limits;
* code execution or file access through crafted content (HTML, XML, JSON, robots.txt,
  sitemaps, RSL, TDMRep) or rule expressions;
* injection into generated reports (HTML, Markdown, CSV);
* tampering with stored evidence that `evidence verify` does not detect.

Profiles that list Python plugin modules (`plugins.modules`, `module:Class` references)
execute that code by design; treat untrusted profiles like untrusted code, or disable
module references with `plugins.allow_module_refs: false`.
