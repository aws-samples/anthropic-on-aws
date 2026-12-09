#!/usr/bin/env python3
"""Offline checks for the CMA examples in OURS below. No AWS calls, no Docker, no network. Run it before a merge.

    python3 tools/check.py            # the paths in OURS, in the working tree, minus git-ignored paths
    python3 tools/check.py --all      # every path under this folder, also those not in OURS
    python3 tools/check.py --staged   # inside a git repo: the redaction checks read what you are about to commit

Use the repo's .venv, so the tests can import anthropic. It prints one PASS, FAIL or SKIP line per check, with
what failed under it, and exits 1 on any FAIL:
- four redaction scans: 12-digit account IDs other than 111122223333, local home paths (/Users/<name>,
  /home/<name>), IAM unique IDs and access key IDs (AROA, AIDA, AKIA, ASIA; EXAMPLE IDs allowed), and request and
  memory store IDs (req_, memstore_; Example IDs allowed). A match is
  reported as file, line and category, never the value, so a log of a failed run leaks nothing;
- the copied-file check (COPY_SOURCES below: every copy of prices.py and cma_trace.py equals its source);
- relative links and #anchors in every Markdown file;
- the skill frontmatter rules (Anthropic's spec, as awslabs/agent-plugins checks it) on every SKILL.md;
- each folder's offline tests (test_*.py), run with AWS credentials and config hidden from them. A test file that
  runs zero tests fails, and so does a scope with no test files.

Scope. Only the paths in OURS, unless --all. By default every check reads the working tree and skips what the .gitignore files exclude, as `git add .`
would. That misses a file already tracked under an ignored folder, and staged content that differs from the file
on disk. --staged closes both for the redaction checks: they read every blob in the git index (`git ls-files
--cached`, the same bytes as `git show :path`), ignored folders and .env included. The other checks still read the
working tree. Standard library only, plus the git command for --staged.
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules"}
SHOW = 15  # failing lines shown per check

# The paths this checker covers: every example, and tools/. Add a path here when you add an example.
OURS = ["0_quickstart/account-setup", "0_quickstart/check-setup", "0_quickstart/first-agent",
        "0_quickstart/migrate-from-claude-platform", "1_infrastructure/custom-tool-runner-image",
        "2_features_and_patterns/approval-workflow", "2_features_and_patterns/skills",
        "2_features_and_patterns/evaluate-and-improve", "3_use_cases", "4_manage_and_operate", "tools", "requirements.txt", "README.md"]
SCOPE = OURS  # None with --all


def in_scope(path, is_dir=False):
    """path: relative to ROOT. A folder is in scope if it is inside a scope entry or on the way to one."""
    if SCOPE is None:
        return True
    if any(path == s or path.startswith(s + "/") for s in SCOPE):
        return True
    return is_dir and any(s.startswith(path + "/") for s in SCOPE)

# Copied files, so that each folder runs on its own: the source, then every other file with the same name must
# match it. Edit the source, then copy it over every copy.
COPY_SOURCES = ["4_manage_and_operate/cost-control/prices.py", "4_manage_and_operate/observe-a-session/cma_trace.py"]

# test_*.py files that are not these examples' tests.
NOT_TESTS = {
    "0_quickstart/migrate-from-claude-platform/example_data/iterate/test_calc.py":
        "the cookbook task's own test: it fails until the agent fixes calc.py",
}

# awslabs/agent-plugins schemas/skill-frontmatter.schema.json (additionalProperties: false) and
# tools/markdownlint-frontmatter.cjs.
SKILL_KEYS = {"name": str, "description": str, "license": str, "metadata": dict, "allowed-tools": str,
              "argument-hint": str, "context": str, "agent": str, "model": str, "user-invocable": bool,
              "disable-model-invocation": bool}

results = []  # True, False, or None for a skip


def report(ok, title, lines=()):
    results.append(ok)
    print(f"{'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {title}")
    lines = list(lines)
    for line in lines[:SHOW]:
        print(f"      {line}")
    if len(lines) > SHOW:
        print(f"      ... {len(lines) - SHOW} more")


def rel(path):
    return path.relative_to(ROOT).as_posix()


# .gitignore rules, so the checks see what git would commit. Local files such as runs/ and exports/ hold real
# account IDs by design; git never commits them. Supported: comments, !negation, a trailing / for directories,
# patterns anchored by a /, and * ? [] **.

def glob_regex(pattern):
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out, i = out + "/.*", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        elif pattern[i] == "[" and "]" in pattern[i + 1:]:
            j = pattern.index("]", i + 1)
            out, i = out + "[" + pattern[i + 1:j].replace("!", "^", 1) + "]", j + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


_rules = {}


def rules_in(folder):
    if folder not in _rules:
        rules, f = [], folder / ".gitignore"
        if f.is_file():
            for raw in f.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.rstrip()
                if not line or line.startswith("#"):
                    continue
                negate = line.startswith("!")
                line = line[1:] if negate else line
                dir_only = line.endswith("/")
                line = line.rstrip("/")
                anchored = "/" in line
                rules.append((glob_regex(line.lstrip("/")), negate, dir_only, anchored))
        _rules[folder] = rules
    return _rules[folder]


def ignored(path, is_dir):
    verdict = False
    for base in [ROOT] + [ROOT.joinpath(*path.relative_to(ROOT).parts[:k])
                          for k in range(1, len(path.relative_to(ROOT).parts))]:
        sub = path.relative_to(base).as_posix()
        for regex, negate, dir_only, anchored in rules_in(base):
            if dir_only and not is_dir:
                continue
            if regex.fullmatch(sub if anchored else path.name):
                verdict = not negate
    return verdict


def files(suffix=None, include_ignored=False):
    for top, dirs, names in os.walk(ROOT):
        keep = []
        for d in sorted(dirs):
            if d in SKIP_DIRS or not in_scope((Path(top) / d).relative_to(ROOT).as_posix(), True):
                continue
            if not include_ignored and ignored(Path(top) / d, True):
                continue
            keep.append(d)
        dirs[:] = keep
        for name in sorted(names):
            path = Path(top) / name
            if suffix is not None and not name.endswith(suffix):
                continue
            if not in_scope(path.relative_to(ROOT).as_posix()):
                continue
            if not include_ignored and ignored(path, False):
                continue
            yield path


def ignored_files():
    tracked = set(files())
    return [p for p in files(include_ignored=True) if p not in tracked]


# 1. Redaction: four regex scans, for account IDs, home paths, IAM unique or access key IDs, and request and
# memory store IDs. Each match is judged on its own, so a real account ID on a line that also holds 111122223333
# still fails.

REDACTION = [
    # (title, pattern, is it a finding, category for the report, skip .env in the working tree)
    ("no account IDs (12-digit numbers other than 111122223333)", re.compile(r"\b[0-9]{12}\b"),
     lambda m: m != "111122223333", lambda m: "account ID", True),
    ("no local home paths (/Users/<name>, /home/<name>)", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+"),
     lambda m: True, lambda m: f"home path /{m.split('/')[1]}/<name>", True),
    ("no IAM unique IDs or access key IDs (AROA, AIDA, AKIA, ASIA)",
     re.compile(r"(?:AROA|AIDA|AKIA|ASIA)[A-Z0-9]{16}"), lambda m: "EXAMPLE" not in m,
     lambda m: {"AROA": "IAM role ID", "AIDA": "IAM user ID", "AKIA": "access key ID",
                "ASIA": "temporary access key ID"}[m[:4]] + f" ({m[:4]}...)", False),
    ("no request IDs or memory store IDs (req_, memstore_; Example IDs allowed)",
     re.compile(r"\b(?:req|memstore)_[A-Za-z0-9]{20,}"), lambda m: "Example" not in m,
     lambda m: "request ID" if m.startswith("req_") else "memory store ID", False),
]


def scan(items, skip_env=True):
    """items: (name for the report, bytes). Returns {title: ["file:line: category, ..."]}: never the value."""
    found = {title: [] for title, *_ in REDACTION}
    for name, data in items:
        text = data.decode("utf-8", errors="replace")
        binary = "\0" in text[:8192]
        for title, pattern, bad, category, env_skippable in REDACTION:
            if skip_env and env_skippable and name.rsplit("/", 1)[-1] == ".env":
                continue
            for n, line in enumerate(text.splitlines(), 1):
                hits = [m.group(0) for m in pattern.finditer(line) if bad(m.group(0))]
                if hits:
                    kinds = sorted({category(h) for h in hits})
                    where = f"{name} (binary)" if binary else f"{name}:{n}"
                    found[title].append(f"{where}: {len(hits)} x {', '.join(kinds)}")
                    if binary:
                        break
    return found


def redaction():
    found = scan((rel(p), p.read_bytes()) for p in files())
    skipped = ignored_files()
    local = scan((rel(p), p.read_bytes()) for p in skipped)
    for title, *_ in REDACTION:
        holders = sorted({line.split(":")[0].split(" (")[0] for line in local[title]})
        note = f"; {len(holders)} of {len(skipped)} git-ignored files skipped hold matches" if holders else ""
        report(not found[title], title + note, found[title])
    if any(local.values()):
        holders = sorted({line.split(":")[0].split(" (")[0] for lines in local.values() for line in lines})
        def ignored_root(p):
            """The highest folder git ignores on the way to p, or p itself."""
            parts = Path(p).parts
            for k in range(1, len(parts)):
                folder = ROOT.joinpath(*parts[:k])
                if ignored(folder, True):
                    return rel(folder) + "/"
            return p
        tops = sorted({ignored_root(h) for h in holders})
        print(f"      note: git won't commit those files; never copy a folder by hand. They are under: {', '.join(tops)}")


def git(*args, data=None):
    run = subprocess.run(["git", *args], cwd=ROOT, input=data, capture_output=True)
    if run.returncode != 0:
        raise RuntimeError(run.stderr.decode(errors="replace").strip() or f"git {args[0]} exited {run.returncode}")
    return run.stdout


def staged_blobs():
    """(path relative to ROOT, bytes) for every entry in the git index under ROOT: what the next commit holds."""
    entries = []
    for record in git("ls-files", "--cached", "--stage", "-z").split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, sha, _stage = meta.split()
            if mode != b"160000" and in_scope(path.decode()):  # a submodule has no blob here
                entries.append((path.decode(), sha))
    out = git("cat-file", "--batch", data=b"".join(sha + b"\n" for _, sha in entries))
    blobs, i = [], 0
    for path, sha in entries:
        header_end = out.index(b"\n", i)
        size = int(out[i:header_end].split()[2])
        blobs.append((path, out[header_end + 1:header_end + 1 + size]))
        i = header_end + 1 + size + 1
    return blobs


def redaction_staged():
    try:
        blobs = staged_blobs()
    except (RuntimeError, FileNotFoundError) as e:
        report(False, "redaction checks on the git index (--staged)", [f"can't read the index: {e}"])
        return
    under_ignored = sum(1 for path, _ in blobs
                        if any(ignored(ROOT.joinpath(*Path(path).parts[:k]), True) for k in range(1, len(Path(path).parts)))
                        or ignored(ROOT / path, False))
    found = scan(blobs, skip_env=False)
    for title, *_ in REDACTION:
        report(not found[title], f"{title}: {len(blobs)} staged blobs, {under_ignored} of them git-ignored on disk",
               found[title])


# 2. Copied files.

def copies():
    problems, count = [], 0
    for source in COPY_SOURCES:
        src = ROOT / source
        if not src.exists():
            problems.append(f"{source}: the source is missing")
            continue
        for path in files(src.name):
            if path.name == src.name and path != src:
                count += 1
                if path.read_bytes() != src.read_bytes():
                    problems.append(f"{rel(path)} differs from {source}")
    report(not problems, f"copied files match their source ({count} copies of {len(COPY_SOURCES)} files)", problems)


# 3. Links and anchors.

FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REF_DEF = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*<?(\S+?)>?(?:\s+\"[^\"]*\")?\s*$")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ANCHOR = re.compile(r"<a\s+[^>]*?(?:name|id)=\"([^\"]+)\"", re.I)


def prose_lines(text):
    """(line number, line) outside fenced code blocks, with inline code removed."""
    fence = None
    for n, line in enumerate(text.splitlines(), 1):
        m = FENCE.match(line)
        if m:
            if fence is None:
                fence = m.group(1)
            elif line.strip().startswith(fence):
                fence = None
            continue
        if fence is None:
            yield n, re.sub(r"`+[^`]*`+", "", line)


def slug(heading):
    """GitHub's heading anchor: rendered text, lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text).replace("`", "")
    text = re.sub(r"(\*\*|__|\*)", "", text).lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


_anchors = {}


def anchors(path):
    if path not in _anchors:
        seen, out = {}, set()
        text = path.read_text(encoding="utf-8", errors="replace")
        fence = None
        for line in text.splitlines():
            m = FENCE.match(line)
            if m:
                fence = m.group(1) if fence is None else (None if line.strip().startswith(fence) else fence)
                continue
            if fence:
                continue
            out.update(HTML_ANCHOR.findall(line))
            h = HEADING.match(line)
            if h:
                s = slug(h.group(2))
                k = seen.get(s, 0)
                seen[s] = k + 1
                out.add(s if k == 0 else f"{s}-{k}")
        _anchors[path] = out
    return _anchors[path]


def links():
    problems, count = [], 0
    for md in files(".md"):
        text = md.read_text(encoding="utf-8", errors="replace")
        for n, line in prose_lines(text):
            targets = [m.group(1) for m in INLINE_LINK.finditer(line)]
            ref = REF_DEF.match(line)
            if ref:
                targets.append(ref.group(2))
            for target in targets:
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("//"):
                    continue  # a URL: not checked offline
                count += 1
                where = f"{rel(md)}:{n}: {target}"
                path_part, _, anchor = target.partition("#")
                path_part = unquote(path_part)
                dest = md if not path_part else ((ROOT / path_part.lstrip("/")) if path_part.startswith("/")
                                                 else (md.parent / path_part)).resolve()
                if ROOT not in dest.parents and dest != ROOT:
                    problems.append(f"{where} (leaves the repo)")
                    continue
                if not dest.exists():
                    problems.append(f"{where} (no such file)")
                    continue
                if anchor:
                    page = dest / "README.md" if dest.is_dir() else dest
                    if page.suffix == ".md" and page.exists() and unquote(anchor).lower() not in anchors(page):
                        problems.append(f"{where} (no heading #{anchor} in {rel(page)})")
    report(not problems, f"relative links and anchors resolve ({count} checked)", problems)


# 4. Skill frontmatter.

def parse_frontmatter(text):
    """The small YAML subset SKILL.md frontmatter uses: scalars, quoted strings, booleans, > and | blocks,
    and one level of mapping. Raises ValueError on anything else."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("no frontmatter: the file must start with ---")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ValueError("frontmatter has no closing ---")
    body, data, i = lines[1:end], {}, 0
    while i < len(body):
        line = body[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not m:
            raise ValueError(f"line {i + 2}: can't parse {line!r}")
        key, raw = m.group(1), m.group(2).strip()
        if key in data:
            raise ValueError(f"duplicate key {key!r}")
        block = []
        while i + 1 < len(body) and (body[i + 1].startswith((" ", "\t")) or not body[i + 1].strip()):
            i += 1
            block.append(body[i])
        if raw in (">", "|", ">-", "|-", ">+", "|+"):
            parts = [b.strip() for b in block]
            data[key] = (" " if raw[0] == ">" else "\n").join(p for p in parts if p).strip()
        elif raw == "":
            sub = {}
            for b in block:
                if b.strip():
                    sm = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.*)$", b)
                    if not sm:
                        raise ValueError(f"{key}: can't parse {b!r}")
                    sub[sm.group(1)] = scalar(sm.group(2).strip())
            data[key] = sub
        else:
            if any(b.strip() for b in block):
                raw = " ".join([raw] + [b.strip() for b in block if b.strip()])
            data[key] = scalar(raw)
        i += 1
    return data


def scalar(raw):
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    if raw in ("true", "false"):
        return raw == "true"
    return raw


def skills():
    found = sorted(p for p in files("SKILL.md") if p.name == "SKILL.md")
    if not found:
        report(None, "skill frontmatter: no SKILL.md in scope")
    for path in found:
        problems = []
        try:
            fm = parse_frontmatter(path.read_text(encoding="utf-8"))
        except ValueError as e:
            report(False, f"skill frontmatter: {rel(path)}", [str(e)])
            continue
        for key in ("name", "description"):
            if key not in fm:
                problems.append(f"missing {key!r}")
        for key, value in fm.items():
            if key not in SKILL_KEYS:
                problems.append(f"key {key!r} is not allowed (allowed: {', '.join(sorted(SKILL_KEYS))})")
            elif not isinstance(value, SKILL_KEYS[key]):
                problems.append(f"{key!r} must be a {SKILL_KEYS[key].__name__}, got {value!r}")
        name, desc = fm.get("name"), fm.get("description")
        if isinstance(name, str):
            if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
                problems.append(f"name {name!r} must match ^[a-z][a-z0-9-]*$")
            if len(name) > 64:
                problems.append(f"name is {len(name)} characters; the limit is 64")
            if "--" in name:
                problems.append("name has consecutive hyphens")
            if re.search(r"\b(anthropic|claude)\b", name, re.I):
                problems.append("name contains a reserved word (anthropic, claude)")
            if re.search(r"<[^>]+>", name):
                problems.append("name contains an XML tag")
            if name != path.parent.name:
                problems.append(f"name {name!r} differs from its folder {path.parent.name!r}")
        if isinstance(desc, str):
            if not 20 <= len(desc) <= 1024:
                problems.append(f"description is {len(desc)} characters; it must be 20 to 1024")
            if re.search(r"<[^>]+>", desc):
                problems.append("description contains an XML tag")
        if fm.get("context") not in (None, "fork"):
            problems.append(f"context must be 'fork', got {fm['context']!r}")
        detail = f"name {name}, description {len(desc) if isinstance(desc, str) else '?'} characters"
        report(not problems, f"skill frontmatter: {rel(path)} ({detail})", problems)


# 5. Offline tests.

def tests():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("AWS_") and k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK")}
    # Hide credentials and config, so a test that calls AWS fails instead of reaching an account.
    env.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true",
               AWS_REGION="us-east-1", PYTHONDONTWRITEBYTECODE="1")
    try:
        import anthropic  # noqa: F401
        have_sdk = True
    except ImportError:
        have_sdk = False
    found = 0
    for path in files(".py"):
        if not (path.name.startswith("test_") and "output" not in path.relative_to(ROOT).parts):
            continue
        found += 1
        if rel(path) in NOT_TESTS:
            report(None, f"tests: {rel(path)}: {NOT_TESTS[rel(path)]}")
            continue
        source = path.read_text(encoding="utf-8")
        cmd = [sys.executable, "-B", path.name] if "__main__" in source else \
            [sys.executable, "-B", "-m", "unittest", path.stem]
        try:
            run = subprocess.run(cmd, cwd=path.parent, env=env, capture_output=True, text=True, timeout=300)
            out, code = (run.stdout + run.stderr).strip().splitlines(), run.returncode
        except subprocess.TimeoutExpired:
            out, code = ["timed out after 300 seconds"], -1
        summary = next((l for l in reversed(out) if re.match(r"^(OK|FAILED|Ran \d+)", l)), out[-1] if out else "")
        if code == 0 and any(re.match(r"^(Ran 0 tests|NO TESTS RAN)", l) for l in out):
            report(False, f"tests: {rel(path)} ran zero tests", out[-SHOW:])
        elif code == 0:
            report(True, f"tests: {rel(path)} ({summary})")
        else:
            lines = [l for l in out if re.search(r"Error|FAIL|assert|Traceback", l)] or out[-SHOW:]
            if not have_sdk and any("No module named 'anthropic'" in l for l in out):
                lines.insert(0, "anthropic isn't installed for this python: use the repo's .venv "
                                "(pip install -r requirements.txt)")
            report(False, f"tests: {rel(path)} (exit {code})", lines)
    if not found:
        report(False, "tests: no test_*.py found in scope")


def main():
    parser = argparse.ArgumentParser(
        description="Offline checks for the repo: redaction, copied files, links, skill frontmatter, offline tests. "
                    "Scope: the working tree minus git-ignored paths. With --staged, the redaction checks read the "
                    "git index instead: every staged and tracked blob, also under ignored folders.")
    parser.add_argument("--staged", action="store_true",
                        help="inside a git repo, run the redaction checks on the blobs in the index (what the next "
                             "commit holds) instead of the working tree")
    parser.add_argument("--all", action="store_true",
                        help="check every path under this folder, not only OURS")
    args = parser.parse_args()
    global SCOPE
    SCOPE = None if args.all else OURS
    print(f"# paths: {'all' if args.all else ', '.join(OURS)}")
    print(f"# tools/check.py on {ROOT.name}/, python {sys.version.split()[0]}")
    if args.staged:
        print("# scope: redaction checks read the git index (staged and tracked blobs, ignored folders included); "
              "the other checks read the working tree minus git-ignored paths")
        redaction_staged()
    else:
        print("# scope: the working tree minus git-ignored paths. Tracked files under ignored folders and staged "
              "changes are not seen: run with --staged before you commit")
        redaction()
    copies()
    links()
    skills()
    tests()
    passed, failed, skipped = results.count(True), results.count(False), results.count(None)
    print(f"# {passed} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
