#!/usr/bin/env python3
"""Find Python files and tests that depend on a change, without importing them."""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict, deque
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tokenize

EXCLUDE = {"build", "dist", "__pycache__", "venv", "env", "node_modules", "site-packages"}


def discover(root, exclude, warnings):
    def warn(error):
        warnings.append(f"Cannot scan {os.path.relpath(error.filename, root)}")

    for directory, dirs, files in os.walk(root, onerror=warn):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in EXCLUDE | exclude)
        for file in sorted(files):
            path = Path(directory) / file
            if file.endswith(".py") and not file.startswith(".") and not path.is_symlink() and path.is_file():
                yield path.relative_to(root).as_posix()


def dotted(path, source):
    name = Path(path)
    if source and name.is_relative_to(source):
        name = name.relative_to(source)
    parts = name.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imports(tree, package):
    """Yield possible local targets and the importing line, including package initializers."""
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            names = [alias.name for alias in item.names]
        elif isinstance(item, ast.ImportFrom):
            base = item.module or ""
            if item.level:
                parts = package.split(".") if package else []
                if item.level > len(parts):
                    continue
                prefix = parts[:len(parts) + 1 - item.level]
                base = ".".join(prefix + ([base] if base else []))
            names = [base] + [base + "." + a.name for a in item.names if a.name != "*"]
        else:
            continue
        for name in names:
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                yield ".".join(parts[:end]), item.lineno


def scan(root, source=None, exclude=()):
    warnings = []
    paths = sorted(discover(root, set(exclude), warnings))
    by_name = defaultdict(list)
    for path in paths:
        name = dotted(path, source)
        if name:
            by_name[name].append(path)
    for name, matches in by_name.items():
        if len(matches) > 1:
            warnings.append(f"Ambiguous module {name} (included all matches)")
    edges = {}
    for path in paths:
        module = dotted(path, source)
        package = module if Path(path).name == "__init__.py" else module.rpartition(".")[0]
        try:
            with tokenize.open(root / path) as stream:
                tree = ast.parse(stream.read(), filename=path)
        except (OSError, SyntaxError, ValueError, RecursionError) as exc:
            warnings.append(f"{path}: skipped imports ({type(exc).__name__})")
            continue
        for name, line in imports(tree, package):
            for target in by_name.get(name, ()):
                if target != path:
                    pair = (path, target)
                    edges[pair] = min(edges.get(pair, line), line)
    return paths, edges, warnings


def is_test(path):
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py") or name == "test.py"


def trace(paths, edges, starts, warnings=(), max_hops=None):
    """Multi-source BFS. Each reached file gets a single shortest witness."""
    reverse = defaultdict(list)
    for (caller, target), line in sorted(edges.items()):
        reverse[target].append((caller, line))
    queue = deque(sorted(set(starts)))
    if set(queue).difference(paths):
        raise ValueError("Selected file not in scan")
    reached = {path: dict(path=path, depth=0, via=None, line=None, test=is_test(path))
               for path in queue}
    while queue:
        target = queue.popleft()
        if max_hops is not None and reached[target]["depth"] >= max_hops:
            continue
        for caller, line in reverse[target]:
            if caller in reached:
                continue
            reached[caller] = dict(path=caller, depth=reached[target]["depth"] + 1,
                                   via=target, line=line, test=is_test(caller))
            queue.append(caller)
    notes = list(warnings)
    if any(any(ord(c) < 32 for c in path) for path in reached):
        notes.append("A path includes control characters. Inspect the filenames before running tests.")
    fixtures = [p for p in reached if Path(p).name == "conftest.py"]
    if fixtures:
        notes.append(f"{fixtures[0]}: pytest can load fixtures without imports. Run the full suite.")
    return dict(scanned=len(paths), links=len(edges), files=list(reached.values()),
                warnings=notes, max_hops=max_hops, full_suite=bool(notes))


def trail(report, path):
    index = {row["path"]: row for row in report["files"]}
    while path:
        row = index[path]
        yield path + (f":{row['line']}" if row["line"] else "")
        path = row["via"]


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def git_changes(root, revision):
    commit = git(root, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}").strip()
    diff = git(root, "diff", "--no-ext-diff", "--no-textconv", "--relative", "--name-only",
               "--no-renames", "-z", commit.decode("ascii"), "--", ".")
    new = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    changes = {os.fsdecode(p) for p in (diff + new).split(b"\0") if p.endswith(b".py")}
    return commit.decode("ascii"), changes


def patch_for(root, base, path):
    """Read a tracked diff, or show a bounded preview of an untracked file."""
    patch = git(root, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                "--no-color", "--relative", "--no-renames", "--unified=3", base, "--", path)
    if patch:
        text = patch.decode("utf-8", errors="replace")
        lines = text.splitlines()
        first = next((i for i, line in enumerate(lines) if line.startswith("@@ ")), 0)
        lines = lines[first:]
    else:
        with (root / path).open("rb") as stream:
            content = stream.read(65537)
        if len(content) > 65536 or b"\0" in content:
            return ["Preview omitted for a large or binary untracked file."]
        lines = ["+ " + line for line in content.decode("utf-8", "replace").splitlines()]
    preview = [line[:500] + (" …" if len(line) > 500 else "") for line in lines[:160]]
    if len(lines) > 160:
        preview.append("… Preview truncated. Inspect the full diff in Git.")
    return preview or ["Empty file or no visible line changes."]


def review_changes(root, base, starts, report, edges):
    """Keep independent paths for overlapping edits. Never infer coverage."""
    if len(starts) > 60:
        raise ValueError("More than 60 changed files. Use --html for the aggregate view.")
    reverse = defaultdict(list)
    for (caller, target), line in sorted(edges.items()):
        reverse[target].append((caller, line))
    changes = []
    for path in sorted(starts):
        parents = {path: None}
        queue = deque([path])
        tests = []
        while queue:
            current = queue.popleft()
            if is_test(current):
                tests.append(current)
            for caller, line in reverse[current]:
                if caller not in parents:
                    parents[caller] = (current, line)
                    queue.append(caller)
        sample = []
        for test in tests[:40]:
            chain = []
            node = test
            while parents[node]:
                target, line = parents[node]
                chain.append(f"{node}:{line}")
                node = target
            sample.append(chain + [path])
        changes.append(dict(path=path, diff=patch_for(root, base, path),
                            count=len(tests), trails=sample))
    gaps = sum(not item["count"] for item in changes)
    if gaps:
        report["warnings"].append(f"No static test path for {gaps} changed file(s). Check manually.")
        report["full_suite"] = True
    report["review"] = dict(base=base[:10], changes=changes)


def text_report(report):
    files = report["files"]
    tests = sorted(row["path"] for row in files if row["test"])
    lines = [f"{report['scanned']} scanned | {len(files)} in scope | {len(tests)} test files"]
    if report["max_hops"] is not None:
        lines.append(f"Limited to {report['max_hops']} import hops")
    for row in files:
        label = "start" if not row["depth"] else f"+{row['depth']}"
        suffix = f":{row['line']} imports {row['via']}" if row["via"] else ""
        lines.append(f"  {label:>5}  {row['path']}{suffix}")
    if report["full_suite"]:
        lines.extend(["", "Incomplete selection. Run the full suite:", "python -m pytest"])
    elif tests:
        lines.extend(["", shlex.join(["python", "-m", "pytest", "--", *tests])])
    lines.extend("Warning: " + msg for msg in report["warnings"])
    return "\n".join("".join(c if c.isprintable() else ascii(c)[1:-1] for c in line)
                     for line in lines)


def html_report(report):
    data = json.dumps(report).replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026")
    return PAGE.replace("__REPORT__", data)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("files", nargs="*", help="Python files relative to the project root")
    cli.add_argument("--root", type=Path, default=Path("."), help="project folder (default: cwd)")
    cli.add_argument("--source", help="import root, e.g. lib (default: src if present, else .)")
    cli.add_argument("--exclude", action="append", default=[], help="skip a directory name, repeatable")
    cli.add_argument("--since", metavar="REF", help="include changes since a Git revision and untracked files")
    cli.add_argument("--why", metavar="PATH", help="print a shortest import path for this file")
    cli.add_argument("--max-hops", type=int, help="stop after this many import steps (0 = starting files only)")
    formats = cli.add_mutually_exclusive_group()
    formats.add_argument("--json", action="store_true", help="write machine-readable output to stdout")
    formats.add_argument("--html", type=Path, help="save an interactive report (new file)")
    formats.add_argument("--review", type=Path, metavar="FILE.html",
                         help="review changes since HEAD or --since REF. Embeds source diffs, including untracked Python files")
    cli.add_argument("--force", action="store_true", help="replace an existing HTML report")
    args = cli.parse_args(argv)
    if args.review:
        if args.files or args.why or args.max_hops is not None:
            cli.error("--review uses all changed Python files and full import distance")
        args.since = args.since or "HEAD"
        args.html = args.review
    if args.max_hops is not None and args.max_hops < 0:
        cli.error("--max-hops cannot be negative")
    if not args.files and not args.since:
        cli.error("provide a file or --since REF")
    if args.why and (args.json or args.html):
        cli.error("--why requires text output")
    root = args.root.resolve()
    if not root.is_dir():
        cli.error("invalid project folder")
    source = Path(args.source or ("src" if (root / "src").is_dir() else "."))
    if source.is_absolute() or ".." in source.parts or not (root / source).is_dir():
        cli.error("--source must name a directory under --root")
    paths, edges, warnings = scan(root, source, args.exclude)
    try:
        starts = {Path(p).as_posix() for p in args.files}
        base, changed = git_changes(root, args.since) if args.since else (None, set())
        for path in sorted(changed):
            if path in paths:
                starts.add(path)
            else:
                warnings.append(f"{path}: removed or excluded, not traced")
        if starts.difference(paths):
            cli.error("missing or excluded: " + ", ".join(sorted(starts.difference(paths))))
        if not starts:
            cli.error("no current Python files to trace. " + " ".join(warnings))
        report = trace(paths, edges, starts, warnings, args.max_hops)
        if args.review:
            review_changes(root, base, starts, report, edges)
        if args.why:
            try:
                print(" -> ".join(trail(report, Path(args.why).as_posix())))
            except KeyError:
                cli.error("no import path in the selected scope for " + args.why)
            for item in warnings:
                print("Warning: " + item, file=sys.stderr)
        elif args.json:
            print(json.dumps(report, indent=2))
        elif args.html:
            if args.html.is_symlink():
                cli.error("refusing to write a report through a symlink")
            if args.html.suffix.lower() != ".html":
                cli.error("use an .html output filename")
            with args.html.open("w" if args.force else "x", encoding="utf-8") as stream:
                stream.write(html_report(report))
            if args.review:
                print("Private review. This file contains source diffs. Check before sharing.")
            print(f"Saved {args.html} ({len(report['warnings'])} warnings)")
        else:
            print(text_report(report))
    except (OSError, ValueError) as error:
        cli.error(str(error))


PAGE = r"""
<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>Import Trails · Change report</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f6f3;color:#162b30;font:15px/1.5 system-ui,sans-serif}
main,header>div{max-width:1130px;margin:auto;padding:0 26px}
header{background:#102f34;color:white}header>div,.row,.stat,aside,nav,.item{display:flex;align-items:center;gap:12px}
header>div{height:64px;font-size:19px;letter-spacing:-.6px;font-weight:680}
header span{font-size:12px;letter-spacing:.02em;font-weight:500;margin-left:auto;color:#c4e6dd}
h1{font-size:clamp(26px,4vw,36px);margin:23px 0 0;letter-spacing:-.045em;line-height:1.3}
h2{font-size:18px;margin:0;letter-spacing:-.4px}p{margin:3px 0 0;color:#516668;font-size:14px}
small,.dim{color:#536b6e;font-size:13px}button,input,select{font:inherit;cursor:pointer;border:1px solid #cbd8d6;border-radius:8px;background:white;color:inherit;padding:8px 12px}
button:hover{background:#e6f3ee}button:focus-visible,input:focus-visible{outline:3px solid #2785d0;outline-offset:1px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:21px 0 16px}
section,.stat,aside,details{background:white;border:1px solid #dbe3e0;border-radius:13px}
.stat{align-items:start;flex-direction:column;gap:1px;padding:13px 18px;font-size:13px;color:#476265;font-weight:550}
.stat strong{font-size:29px;line-height:1.25;letter-spacing:-1px;color:#132f33}
.stat:last-child{background:#dcf6e9;border-color:#b8e6d0;color:#155f4a}
.layout{display:grid;grid-template-columns:1.05fr 1fr;gap:16px}section{min-width:0;overflow:hidden}
.pad{padding:18px 20px 14px}.row{justify-content:space-between;flex-wrap:wrap}
input{cursor:text;width:100%;font-size:14px;margin-top:14px;background:#f8faf9}
nav{gap:3px;background:#edf2ef;padding:3px;border-radius:9px}
nav button{border:0;padding:4px 11px;font-size:13px;background:transparent;color:#4f6666}
nav button[aria-pressed=true]{background:white;box-shadow:0 1px 3px #1133331f;color:#122c31;font-weight:600}
#list{height:325px;overflow:auto;border-top:1px solid #e3ebe8}
code,.file{font:13px/1.5 ui-monospace,"Cascadia Code",Consolas,monospace;overflow-wrap:anywhere}
.item{width:100%;border:0;border-bottom:1px solid #edf1ef;padding:13px 20px;border-radius:0;text-align:left}
.item[aria-pressed=true]{box-shadow:inset 4px 0 #108665;background:#e4f6ed;color:#005e46}
.item .file{flex:1}.item:focus-visible{outline-offset:-3px}
.tag{font-size:11px;font-weight:650;letter-spacing:.01em;padding:3px 8px;border-radius:6px;background:#edf0fb;color:#52479b}
.origin{background:#fff1ce;color:#835003}.level{min-width:44px;text-align:right;font-size:12px;color:#486366}
#trail{height:350px;overflow:auto;padding:6px 20px 20px;background-image:radial-gradient(#dfe9e4 .8px,transparent .8px);background-size:15px 15px}
.step{padding:12px 14px;background:white;border:1px solid #cfdedb;border-radius:9px;display:flex;align-items:center;gap:12px}
.step .file{flex:1;font-weight:600}.step.end{border-color:#92cfb3;background:#e7f8ef}
.dot{width:12px;height:12px;border-radius:50%;border:3px solid #198564;background:white;flex-shrink:0}
.end .dot{background:#198564}.edge{position:relative;display:flex;align-items:center;height:42px;color:#4e6767;font-size:12px;padding-left:39px}
.edge:before{content:'';position:absolute;left:20px;top:0;height:100%;border-left:2px solid #90b5ac}
.edge:after{content:'';position:absolute;left:17px;bottom:3px;width:6px;height:6px;border:solid #588f82;border-width:0 2px 2px 0;transform:rotate(45deg)}
aside{margin:16px 0 8px;padding:14px 18px;justify-content:space-between;flex-wrap:wrap}
aside select{font-size:13px;max-width:100%}aside code{flex:1;max-height:95px;overflow:auto}aside button{background:#125c4e;color:white;border:0;font-size:13px;font-weight:600}
aside button:hover{background:#103e39}footer{font-size:12px;color:#526c6b;margin:13px 0 22px}
details{padding:13px;background:#fff3d2;margin-bottom:14px;overflow-wrap:anywhere}summary{cursor:pointer}
[hidden]{display:none}
@media(max-width:760px){main,header>div{padding:0 14px}.stats{grid-template-columns:1fr 1fr;gap:7px}.stat{padding:10px 13px}.layout{grid-template-columns:1fr}#list{height:235px}#trail{height:auto;max-height:390px}.item{padding:12px;gap:7px}.pad{padding:14px}aside code{flex-basis:100%}header span{font-size:11px}}
.demo{display:flex;gap:15px;align-items:center;flex-wrap:wrap;font-size:14px;padding:14px 0 0}
.demo a{font-weight:600;text-decoration:none;color:#135548}.demo a:hover{text-decoration:underline}
.demo a:last-child{margin-left:auto;background:#135548;color:white;padding:8px 12px;border-radius:8px}
#review{margin:18px 0 24px}
#reviewGrid{display:grid;grid-template-columns:30% 1fr;align-items:start;gap:14px}
#edits{max-height:465px;overflow:auto}
#edits button{display:block;padding:14px;text-align:left;width:100%;border:none;border-radius:0;border-top:1px solid #e7eceb}
#edits button[aria-pressed=true]{background:#dff5eb;box-shadow:inset 4px 0 #128765}
#edits small{display:block;margin-top:5px}
#edits .blind{color:#994000;font-weight:600}
#patch{background:#112d32;color:#e0f2ef;overflow:auto;padding:10px 0;font:13px/1.7 ui-monospace,Consolas,monospace;max-height:320px}
#patch>div{padding:0 14px;white-space:pre;width:max-content;min-width:100%}
#patch .plus{background:#174d40;color:#a6ffcf}
#patch .minus{background:#522f37;color:#ffd0cc}
#patch .hunk{color:#91ccdd}
#evidence{max-height:270px;overflow:auto}
#evidence details{background:#f6faf8;padding:8px 12px;margin:8px 0}
#evidence code{display:block;padding-top:7px}
#review h2{font-size:16px}
#review+hr{border:0;border-top:1px solid #c9d6d2}
#overview{font-size:23px;letter-spacing:-.6px;margin-top:18px}
@media(max-width:760px){#reviewGrid{grid-template-columns:1fr}#edits{max-height:235px}#patch{font-size:12px}}
</style>
<header><div><svg width="32" height="32" viewBox="0 0 32 32" fill="none" stroke="#7be5b5" stroke-width="2.6"><path d="M7 6v12a7 7 0 0 0 7 7h11M7 19c0-8 18-2 18-12"/><g fill="#102f34"><circle cx="7" cy="6" r="3.5"/><circle cx="25" cy="6" r="3.5"/><circle cx="25" cy="25" r="3.5"/></g></svg>Import Trails<span>Python &nbsp; / &nbsp; Static analysis</span></div></header>
<main>
<h1 id="title">Change impact</h1>
<div id="review" hidden>
<div class="row"><p id="scope"></p><small>Contains source code · Review before sharing</small></div>
<div id="reviewGrid">
<section><h2 class="pad">Python changes</h2><div id="edits"></div></section>
<section><div class="pad row"><strong class="file" id="filename"></strong><small>Diff preview</small></div>
<div id="patch" tabindex="0" aria-label="Code diff"></div><div id="evidence" class="pad" aria-live="polite"></div></section>
</div></div><hr hidden id="rule"><h2 id="overview" hidden>Combined impact</h2><p id="summary"></p>
<div class="stats" id="stats"></div>
<details id="warnings" hidden><summary></summary></details>
<div class="layout">
<section><div class="pad"><div class="row"><h2>Files in scope</h2><nav aria-label="Filter files">
<button aria-pressed="true">All</button><button aria-pressed="false">Direct</button><button aria-pressed="false">Tests</button></nav></div>
<input type="search" id="find" aria-label="Filter by path" placeholder="Filter by path…"></div>
<div id="list"></div></section>
<section><div class="pad"><div class="row"><h2>Import trail</h2><small id="depth"></small></div>
<p>Follow the imports back to a starting file.</p></div>
<div id="trail" aria-live="polite"></div></section>
</div>
<aside id="cmd"><select id="limit" aria-label="Test distance for pytest command"></select><code id="command"></code><button id="copy">Copy pytest command</button></aside>
<footer>Static imports only. Dynamic imports, fixtures and plugins may reach other tests. Review paths before sharing or running commands.</footer>
</main>
<script>
const report=__REPORT__;
if(location.hostname==="riyanshlunia.github.io"&&location.pathname.startsWith("/import-trails/")){
 const bar=document.createElement("div");
 bar.className="demo";
 const project="https://github.com/riyanshlunia/import-trails";
 const options=[[project,"GitHub ↗"],["review.html","Review demo"],["flask.html","Flask demo"],[project+"/releases/latest/download/import_trails.py","Download Python script ↓"]];
 for(const [url,label] of options){
  const link=document.createElement("a");
  link.href=url;link.textContent=label;
  if(link.href!==location.href)bar.append(link)
 }
 document.querySelector("main").prepend(bar)
}
const $=id=>document.getElementById(id);
function el(tag,text,cls=""){const e=document.createElement(tag);e.textContent=text;e.className=cls;return e}
function showReview({changes,base}){
 $("title").textContent="Review your changes";
 for(const id of ["review","overview","rule"])$(id).hidden=false;
 const gaps=changes.filter(c=>!c.count).length;
 $("scope").textContent="Compared with "+base+" · "+changes.length+" files · "+gaps+" without a test path";
 $("reviewGrid").style.marginTop="14px";
 function select(change,button){
  for(const b of $("edits").children)b.setAttribute("aria-pressed",b===button);
  $("filename").textContent=change.path;
  const patch=$("patch"),box=$("evidence");
  patch.replaceChildren();box.replaceChildren();
  for(const line of change.diff){
   const kind=line.startsWith("+")?"plus":line.startsWith("-")?"minus":line.startsWith("@@")?"hunk":"";
   patch.append(el("div",line||" ",kind))
  }
  box.append(el("h2",change.count?"Tests with an import path":"No static test path found"));
  if(!change.count)box.append(el("p","Check fixtures and dynamic imports. Try a focused regression test before merging."));
  for(const trail of change.trails){
   const d=el("details","");d.open=box.children.length===1;
   d.append(el("summary",trail[0],"file"));
   d.append(el("code",trail.length>1?trail.join(" → "):"The changed file is itself a test."));
   box.append(d)
  }
  if(change.count>change.trails.length)box.append(el("p","Showing the 40 nearest tests. See combined impact below."));
  patch.scrollTop=0;patch.scrollLeft=0;box.scrollTop=0
 }
 for(const c of changes){
  const b=el("button","");
  b.append(el("strong",c.path,"file"),el("small",c.count?c.count+(c.count===1?" test file":" test files"):"No test path",c.count?"":"blind"));
  b.onclick=()=>select(c,b);$("edits").append(b)
 }
 select(changes[0],$("edits").firstChild)
}
if(report.review)showReview(report.review);
const files=report.files,index=new Map(files.map(f=>[f.path,f]));
const tests=files.filter(f=>f.test),starts=files.filter(f=>!f.depth);
let active=tests.at(-1)||files.at(-1),mode="All";
$("summary").textContent=(starts.length===1?"Starting from "+starts[0].path:starts.length+" starting files")+" · "+report.scanned+" files scanned · "+report.links+" local import links";
$("summary").style.overflowWrap="anywhere";
if(report.max_hops!==null)$("summary").textContent+=" · Limited to "+report.max_hops+" hops";
for(const [n,label] of [[starts.length,"Starting files"],[files.filter(f=>f.depth===1).length,"Direct importers"],[files.filter(f=>f.depth>1).length,"Indirect importers"],[tests.length,"Test files in scope"]]){
 const card=el("div","","stat");card.append(el("strong",n),label);$("stats").append(card)
}
if(report.warnings.length){
 const w=$("warnings");w.hidden=false;w.open=true;w.firstChild.textContent="Run the full suite · "+report.warnings.length+" scan warning(s)";
 for(const msg of report.warnings)w.append(el("p",msg))
}
function route(){
 const box=$("trail");box.replaceChildren();box.scrollTop=0;
 $("depth").textContent=active?active.depth+(active.depth===1?" hop":" hops"):"";
 if(!active){box.append(el("p","No matching files."));return}
 for(let f=active;f;f=index.get(f.via)){
  const card=el("div","",f.depth?"step":"step end");
  card.append(el("i","","dot"),el("span",f.path,"file"));
  if(!f.depth)card.append(el("span","Start","tag origin"));
  else if(f.test)card.append(el("span","Test","tag"));
  box.append(card);
  if(f.line)box.append(el("div","imports on line "+f.line,"edge"))
 }
}
function render(){
 const q=$("find").value.toLowerCase(),list=$("list");
 const matches=files.filter(f=>f.path.toLowerCase().includes(q)&&(mode==="All"||(mode==="Tests"?f.test:f.depth===1)));
 if(!matches.includes(active))active=matches[0];
 list.replaceChildren();
 if(!matches.length)list.append(el("div","No matching files.","pad dim"));
 for(const f of matches){
  const b=el("button","","item");b.setAttribute("aria-pressed",f===active);
  b.append(el("span",f.path,"file"));
  if(!f.depth)b.append(el("span","Start","tag origin"));
  if(f.test)b.append(el("span","Test","tag"));
  b.append(el("span",f.depth===1?"1 hop":f.depth+" hops","level"));
  b.onclick=()=>{active=f;for(const x of list.children)x.setAttribute("aria-pressed",x===b);route()};
  list.append(b)
 }
 route()
}
for(const button of document.querySelectorAll("nav button")){
 button.onclick=()=>{mode=button.textContent;for(const b of button.parentNode.children)b.setAttribute("aria-pressed",button===b);render()}
}
$("find").oninput=render;
const quote=s=>/^[a-zA-Z0-9_./-]+$/.test(s)?s:"'"+s.replaceAll("'","'\\''")+"'";
const limit=$("limit");
if(report.full_suite)limit.add(new Option("Full suite (recommended)","full"));
limit.add(new Option("All tests in scope","all"));
const depths=Array.from(new Set(tests.map(t=>t.depth))).sort((a,b)=>a-b);
for(const n of depths.slice(0,-1)){
 limit.add(new Option(n===0?"Starting tests":n===1?"Within 1 hop":"Within "+n+" hops",n))
}
limit.hidden=report.full_suite?!tests.length:depths.length<2;
function updateCommand(){
 if(limit.value==="full"){
  $("command").textContent="python -m pytest";
  $("copy").textContent="Copy full suite command";
  return
 }
 const chosen=tests.filter(f=>limit.value==="all"||f.depth<=Number(limit.value));
 $("command").textContent=chosen.length?"python -m pytest -- "+chosen.map(f=>f.path).sort().map(quote).join(" "):"No test filenames found on these import paths.";
 $("copy").hidden=!chosen.length;
 $("copy").textContent="Copy pytest command"
}
limit.onchange=updateCommand;
updateCommand();
$("copy").onclick=async()=>{
 try{await navigator.clipboard.writeText($("command").textContent);$("copy").textContent="Copied"}
 catch{const r=document.createRange();r.selectNodeContents($("command"));getSelection().removeAllRanges();getSelection().addRange(r);$("copy").textContent="Selection ready to copy"}
 setTimeout(updateCommand,1700)
};
render();
</script></html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
