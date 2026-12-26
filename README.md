# Import Trails

**Review a Python diff and see which tests depend on each edit.** Open one local HTML file to read the changes, follow the imports and spot files with no visible test path. Runs on Python 3.10+ with Git. No account or third-party packages required.

[Try a review](https://riyanshlunia.github.io/import-trails/review.html) · [Download the script](https://github.com/riyanshlunia/import-trails/releases/latest/download/import_trails.py) · [Explore Flask](https://riyanshlunia.github.io/import-trails/flask.html) · [Report a bug](https://github.com/riyanshlunia/import-trails/issues/new)

[![Tests](https://github.com/riyanshlunia/import-trails/actions/workflows/tests.yml/badge.svg)](https://github.com/riyanshlunia/import-trails/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-176455)
![MIT license](https://img.shields.io/badge/license-MIT-304b5b)

## Review your changes

[Download `import_trails.py`](https://github.com/riyanshlunia/import-trails/releases/latest/download/import_trails.py) into the directory **above** your Git repo. In the repo, after editing a Python file, run:

```sh
python ../import_trails.py --review review.html
```

Open `review.html`. Pick a file on the left, read its diff and expand a test to see the import lines. Scroll to **Combined impact** for a suggested pytest command. To compare your working tree against a branch, add `--since origin/main`.

**Keep review files private.** The opt-in review includes source from tracked and untracked Python changes. Leave it out of commits. For a report without source, use `python ../import_trails.py --since HEAD --html impact.html`. Both reports work offline.

[![A local diff showing two tests for a rounding change and no test path for a new returns module](docs/review.png)](https://riyanshlunia.github.io/import-trails/review.html)

## What to look for

In the [example review](https://riyanshlunia.github.io/import-trails/review.html), the rounding rule changes from half up to half even. The checkout test never mentions `money`, yet it reaches that module in three imports.

```text
tests/test_checkout.py:3 -> shop/checkout.py:1 -> shop/cart.py:3 -> shop/money.py
```

Does it test rounding? [It adds two whole numbers](example/tests/test_checkout.py). A case using `Decimal("1.005")` would distinguish the two rounding rules. The new returns module has no static test path at all. Both are useful things to check before merging.

An import path shows a dependency. Only a test run can tell you what passed, and passing tests can still miss the changed behavior.


## Try it on the included shop

Python 3.10 or newer is enough. The scanner uses the standard library and never imports the scanned modules.

```sh
git clone https://github.com/riyanshlunia/import-trails.git
cd import-trails
python import_trails.py --root example shop/money.py
python import_trails.py --root example shop/money.py --html impact.html
```

Open `impact.html` in a browser. Select **Tests**, then choose a file to see its shortest import trail. The report works offline and embeds paths, line numbers, counts and warnings. Review filenames before sharing it. No source text is embedded.

The shop has three test files. The change reaches the cart and checkout tests. Shipping imports neither, so the suggested command, run **from the example directory** with pytest installed, is:

```sh
python -m pytest -- tests/test_cart.py tests/test_checkout.py
```

## A real example from Flask

[Open the Flask report](https://riyanshlunia.github.io/import-trails/flask.html) and select **Within 2 hops** next to the pytest command. A change to the JSON provider reaches 24 test files via static imports on [Flask 3.1.2](https://github.com/pallets/flask/tree/3.1.2). Only three are within two imports of the change. The report defaults to **Full suite** because the change also reaches a pytest fixture file. Choose a smaller set for a first pass.

```sh
git clone --depth 1 --branch 3.1.2 https://github.com/pallets/flask.git
python import_trails.py --root flask src/flask/json/provider.py --max-hops 2
```

For example, [line 8 of test_json_tag.py](https://github.com/pallets/flask/blob/3.1.2/tests/test_json_tag.py#L8) imports a submodule of `flask.json`. Its [package initializer](https://github.com/pallets/flask/blob/3.1.2/src/flask/json/__init__.py#L7) imports from the provider. That explains a two-hop match even though the test never names the provider.

## Use it in your project

Save [import_trails.py](https://raw.githubusercontent.com/riyanshlunia/import-trails/main/import_trails.py) outside your project. Run it from the project root. Replace the example paths with your own.

```sh
# One or more files, even if they haven't changed yet
python ../import_trails.py src/shop/money.py src/shop/cart.py

# All local changes, including staged edits and untracked Python files
python ../import_trails.py --since HEAD --html impact.html

# Explain a single test or module
python ../import_trails.py src/shop/money.py --why tests/test_checkout.py

# Compare the working tree to a branch or commit
python ../import_trails.py --since origin/main --json > impact.json
```

Prefer a command on your PATH? Install from a local clone with `python -m pip install .` in an active virtual environment, then use `import-trails` in place of `python ../import_trails.py`.

| Option | Behavior |
| --- | --- |
| `--root DIR` | Interpret inputs relative to DIR. Output paths stay relative to the current directory. |
| `--source DIR` | Resolve packages under DIR as top-level modules. Defaults to `src` when present, otherwise the project root. |
| `--exclude NAME` | Skip directories by name anywhere in the tree. Repeat to exclude more. |
| `--since REF` | Trace current files changed since a Git revision. Deleted paths are reported as skipped. |
| `--max-hops N` | Limit the report to N import steps. Use 1 for direct importers, or omit for unlimited depth. |
| `--why PATH` | Print one shortest import trail. Exits with status 2 if none is found. |
| `--review FILE.html` | Include diff previews for up to 60 changed Python files, using HEAD by default. |
| `--html FILE.html` | Generate a standalone, searchable report. Use `--force` to replace one. |
| `--json` | Print counts, warnings and the reached files to stdout. |

### Reading the JSON

```json
{"path": "tests/test_checkout.py", "depth": 3, "via": "shop/checkout.py", "line": 3, "test": true}
```

Each entry in `files` points one hop closer to a starting file. Here, line 3 of the checkout test imports `shop/checkout.py`. Follow `via` until it is null. Starting files have depth zero. With multiple equal-length routes, the tool selects one deterministically. Check `warnings` for unreadable files, parse failures and ambiguous names.

## Review limits

- The review shows up to 160 lines per diff, 500 characters per line and the nearest 40 test paths per file. Large or binary untracked files have no preview. Use Git for the complete patch.
- Changes to deleted or excluded files produce warnings. If there are no current Python changes to analyze, the command exits with status 2. Use a filename to explore unchanged code.
- The tool recommends the full pytest suite on scan warnings or when a reachable `conftest.py` could supply fixtures. A review also recommends it if any changed file lacks a test path. The JSON field `full_suite` records the recommendation for the selected scope.
- The review uses Git's working tree, including staged and unstaged changes together. Keep generated reports outside version control. Only use Git mode in trusted checkouts.

## What the result means

Import Trails parses Python's AST, builds a reverse index of local imports and walks it breadth-first. Cycles terminate. Imports inside functions and conditional blocks count. Relative imports, package initializers, aliases, and possible submodules in `from package import name` are included.

Use this to pick a first test run and review unfamiliar code. **A missing path does not prove a test is safe to skip.** Run your normal suite before merging.

- Dynamic imports, pytest fixture discovery, plugin registration, custom import hooks and deleted modules can hide dependencies.
- Type-only imports, package initialization and names that match both an attribute and a submodule can add extra matches. The scanner does not resolve runtime `sys.path` changes.
- Tests are recognized by filename (`test_*.py`, `*_test.py`, `test.py`). The suggested command uses POSIX shell quoting and follows the test distance selector independently of path and list filters. Inspect it before running. Only run tests in projects you trust.
- Hidden paths, symlinked files, `build`, `dist`, `venv`, `env`, `__pycache__`, `site-packages` and `node_modules` are skipped. Git ignore rules apply to untracked change discovery, not the full import scan.

## Contributing

A small example with two or three files, the command you ran and the trail you expected makes a useful issue. Please use invented data for private projects.

```sh
python -m unittest discover -s tests -v
python import_trails.py --root example shop/money.py --html docs/index.html --force
```

The second command regenerates the checked-in demo after report changes. The test suite checks it against the example.

[MIT licensed](LICENSE).
