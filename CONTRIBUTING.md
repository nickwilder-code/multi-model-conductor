# Contributing

Use Python 3.9+ standard library only at runtime. Run `python3 -B -m unittest discover -s tests` from this directory. Use synthetic fixtures and temporary homes or repositories. Never use live credentials, billable tasks or private caches in tests. Keep changes focused, add a regression case and document changes in both READMEs where relevant. For safety-sensitive changes include failure and interruption cases. Do not commit local state, fetched datasets or generated archives. Contributions are under the MIT license.
