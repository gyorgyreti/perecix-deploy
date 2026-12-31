# Perecix maintainer guidance

This file only shows the way. For maintainer work read these two files of the private `perecix-internal` repository first, in this order:

1. `../perecix-internal/kozos/szabalyok.md`: the owner's standing rules, and which guide wins if two of them disagree
2. `../perecix-internal/kozos/ai-kiadasi-folyamat.md`: how development and releases go

Then follow this repository's `README.md`: its offline tests run with `python -m unittest -v`, and its "Updating" section says how a new `main` gets onto the two machines. This repository makes the releases of the products and has no release of its own. The products are released only through its MCP server or its page, not by hand-made tags, workflow dispatches or release scripts. Only the owner gives a grant for Perecix Home (`--home-grant`).

## If the private repository is not there

- On a new computer, an authorized maintainer reads the two files on GitHub ([rules](https://github.com/gyorgyreti/perecix-internal/blob/main/kozos/szabalyok.md), [releases](https://github.com/gyorgyreti/perecix-internal/blob/main/kozos/ai-kiadasi-folyamat.md)), or, with the owner's permission, clones it next to this repository: `git clone https://github.com/gyorgyreti/perecix-internal.git perecix-internal`. Never overwrite an existing folder.
- Without access, contribute by the public documentation and do not start a release. Never ask for or show credentials, and do not work around a missing permission.
