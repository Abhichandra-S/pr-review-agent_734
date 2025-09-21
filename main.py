"""
PR Review Agent (single-file)

Why single-file:
- CodeMate environment in the hackathon has no reliable pip/terminal support
  and can behave unpredictably with multi-file relative imports. Keeping
  everything in main.py ensures the agent runs immediately in the Output panel.

What it does:
- Accepts a PR/MR/diff URL (GitHub / GitLab / Bitbucket) OR raw diff text pasted by user.
- Fetches PR changed files (uses public APIs/unified diff endpoints).
- For each changed file, extracts added lines and runs lightweight analysis.
- Provides human-readable feedback, per-file issues, suggestions, and a numeric score.
- Exports a Markdown report (saved locally as `pr_review_report.md`).

Limitations / Notes:
- Unauthenticated API calls are rate-limited. If network fetch fails, paste raw diff.
- Analysis is heuristic-based (no external linters). Works best for Python files.
"""

import urllib.request, urllib.parse, urllib.error
import json, sys, re, math, time
from html import unescape
from urllib.parse import quote_plus

# ---------------------------
# HTTP helpers (standard lib)
# ---------------------------
def http_get(url, headers=None, timeout=10):
    headers = headers or {}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode('utf-8', errors='ignore')
    except Exception as e:
        # print("HTTP GET failed:", e)
        return None

# ---------------------------
# Provider detection & fetch
# ---------------------------
def detect_provider_and_ident(url):
    """
    Return (provider, ident) where provider is 'github'|'gitlab'|'bitbucket'
    and ident contains parsed pieces required for API calls.
    """
    if "github.com" in url:
        # Expect: https://github.com/{owner}/{repo}/pull/{number}
        m = re.search(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
        if m:
            owner, repo, num = m.group(1), m.group(2), m.group(3)
            return "github", {"owner": owner, "repo": repo, "number": num}
    if "gitlab.com" in url:
        # Expect: https://gitlab.com/{path}/-/merge_requests/{iid}
        m = re.search(r"gitlab\.com/(.+)/-/merge_requests/(\d+)", url)
        if m:
            proj_path, iid = m.group(1), m.group(2)
            return "gitlab", {"project_path": proj_path, "iid": iid}
    if "bitbucket.org" in url:
        # Expect: https://bitbucket.org/{workspace}/{repo}/pull-requests/{id}
        m = re.search(r"bitbucket\.org/([^/]+)/([^/]+)/pull-requests/(\d+)", url)
        if m:
            ws, repo, prid = m.group(1), m.group(2), m.group(3)
            return "bitbucket", {"workspace": ws, "repo": repo, "id": prid}
    return None, None

def fetch_github_pr_files(owner, repo, number):
    """
    Fetch files endpoint: /repos/{owner}/{repo}/pulls/{number}/files
    Returns list of dicts: {'filename','patch' (may be None), 'status'}
    """
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}/files"
    txt = http_get(url, headers={"Accept":"application/vnd.github.v3+json"})
    if not txt:
        return None
    try:
        arr = json.loads(txt)
    except:
        return None
    results = []
    for item in arr:
        fname = item.get("filename")
        patch = item.get("patch")  # unified diff fragment
        status = item.get("status")
        results.append({"filename": fname, "patch": patch, "status": status})
    return results

def fetch_gitlab_mr_files(project_path, iid):
    """
    GitLab API: GET /projects/:id/merge_requests/:merge_request_iid/changes
    project_path must be URL-encoded.
    """
    proj_enc = quote_plus(project_path)
    url = f"https://gitlab.com/api/v4/projects/{proj_enc}/merge_requests/{iid}/changes"
    txt = http_get(url)
    if not txt:
        return None
    try:
        j = json.loads(txt)
    except:
        return None
    changes = j.get("changes") or j.get("changes", [])
    results = []
    for ch in changes:
        fname = ch.get("new_path") or ch.get("old_path")
        diff = ch.get("diff") or ch.get("a_mode")  # 'diff' often present
        results.append({"filename": fname, "patch": diff, "status": None})
    return results

def fetch_bitbucket_pr_diff(workspace, repo, prid):
    """
    Bitbucket diff endpoint: GET /repositories/{workspace}/{repo}/pullrequests/{id}/diff
    Returns unified diff text; we'll parse into files.
    """
    url = f"https://api.bitbucket.org/2.0/repositories/{workspace}/{repo}/pullrequests/{prid}/diff"
    txt = http_get(url)
    if not txt:
        return None
    # parse unified diff into file entries
    files = []
    current = None
    header_re = re.compile(r"^diff --git a/(.+) b/(.+)$", re.MULTILINE)
    parts = header_re.split(txt)
    # split may be tricky; fall back to naive parsing
    # Simpler: split on '\n*** ' patterns or 'diff --git'
    splits = re.split(r"(?m)^diff --git ", txt)
    for part in splits[1:]:
        # part starts with "a/path b/path\n..."
        first_line_end = part.find("\n")
        header = part[:first_line_end]
        m = re.match(r"a/(.+) b/(.+)", header.strip())
        fname = m.group(2) if m else header.split()[1] if header else "unknown"
        patch = part[first_line_end+1:]
        files.append({"filename": fname, "patch": patch, "status": None})
    return files

# ---------------------------
# Patch parsing utilities
# ---------------------------
def extract_added_lines_from_patch(patch_text):
    """
    Given a unified diff patch fragment, extract only added lines (+) that are code.
    Returns list of strings (without the leading '+').
    """
    if not patch_text:
        return []
    added = []
    for line in patch_text.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("+") and not line.startswith("+++") :
            # skip the metadata lines and file headers
            # remove leading '+'
            added.append(line[1:])
    return added

# ---------------------------
# Lightweight analyzers
# ---------------------------
import ast

def analyze_python_source(source_text):
    """
    Analyze Python source (best-effort). Returns list of issues.
    """
    issues = []
    # 1) TODO/FIXME
    for i, line in enumerate(source_text.splitlines(), 1):
        if "TODO" in line or "FIXME" in line:
            issues.append((i, "Contains TODO/FIXME comment"))
        if len(line) > 200:
            issues.append((i, "Very long line (>200 chars)"))

    # AST-based checks for Python
    try:
        tree = ast.parse(source_text)
        for node in ast.walk(tree):
            # function length / missing docstring
            if isinstance(node, ast.FunctionDef):
                # number of lines: use lineno and end_lineno if available
                start = getattr(node, "lineno", None)
                end = getattr(node, "end_lineno", None)
                if start and end and (end - start) > 80:
                    issues.append((start, f"Function '{node.name}' is very long ({end-start} lines)"))
                # docstring
                if ast.get_docstring(node) is None:
                    issues.append((node.lineno, f"Function '{node.name}' has no docstring"))
                # look for broad except inside function
                for sub in ast.walk(node):
                    if isinstance(sub, ast.ExceptHandler):
                        if sub.type is None:
                            issues.append((sub.lineno, "Broad 'except:' without specifying exception type"))
            # module-level broad except
            if isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    issues.append((node.lineno, "Broad 'except:' without specifying exception type"))

            # insecure eval/exec
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in ("eval","exec","compile"):
                    issues.append((node.lineno, f"Use of '{node.func.id}' may be insecure"))
            # star imports
            if isinstance(node, ast.ImportFrom):
                if node.names and any(n.name == "*" for n in node.names):
                    issues.append((node.lineno, "Star import detected (from ... import *)"))
    except Exception as e:
        # parsing failed; report as parsing issue
        issues.append((1, f"Failed to parse Python code: {e}"))
    return issues

def analyze_generic_lines(lines):
    """
    Heuristic checks for other languages using lines (list of strings).
    """
    issues = []
    for i, line in enumerate(lines, 1):
        if "TODO" in line or "FIXME" in line:
            issues.append((i, "Contains TODO/FIXME"))
        if len(line) > 200:
            issues.append((i, "Very long line"))
        if line.rstrip() != line:
            issues.append((i, "Trailing whitespace"))
        if re.search(r"system\(|exec\(|popen\(", line):
            issues.append((i, "Potential use of shell execution; check for sanitization"))
    return issues

# ---------------------------
# PR analysis orchestration
# ---------------------------
def analyze_file_from_patch(filename, patch_text):
    """
    Accepts a filename and unified diff patch fragment.
    Extract added lines and run language-appropriate analysis.
    Returns dict: {'filename','issues': [...], 'summary': str}
    """
    added_lines = extract_added_lines_from_patch(patch_text)
    # If no added lines, we still want to inspect patch context
    if not added_lines and patch_text:
        # try to extract context lines (non +/-)
        added_lines = [ln for ln in patch_text.splitlines() if ln and not ln.startswith("@")]
    issues = []
    summary = ""
    lower = filename.lower()
    if lower.endswith(".py"):
        src = "\n".join(added_lines) or patch_text or ""
        issues = analyze_python_source(src)
        summary = "Python file; ran AST & pattern checks."
    else:
        # Generic heuristics
        issues = analyze_generic_lines(added_lines or patch_text.splitlines())
        summary = "Generic file; ran pattern & line-length checks."
    # Build human-friendly issues list
    readable = []
    for lineno, msg in issues:
        readable.append(f"Line {lineno}: {msg}")
    score = compute_file_score(len(readable), filename)
    return {"filename": filename, "issues": readable, "summary": summary, "score": score}

def compute_file_score(num_issues, filename):
    """
    Simple scoring: start at 100, subtract penalty per issue, capped at 0.
    Slightly penalize large files by filename heuristics? Basic for now.
    """
    penalty = num_issues * 8
    base = 100 - penalty
    return max(0, base)

def analyze_pr_files(file_entries):
    """
    file_entries: list of dicts with 'filename' and 'patch'
    Returns list of per-file reports and overall score.
    """
    reports = []
    total_score = 0
    for fe in file_entries:
        fname = fe.get("filename","(unknown)")
        patch = fe.get("patch") or ""
        rep = analyze_file_from_patch(fname, patch)
        reports.append(rep)
        total_score += rep["score"]
    overall = int(total_score / len(reports)) if reports else 0
    return reports, overall

# ---------------------------
# Reporting
# ---------------------------
def format_feedback(reports, overall_score, source_url=None):
    lines = []
    lines.append("# PR Review Report")
    if source_url:
        lines.append(f"**Source:** {source_url}")
    lines.append(f"**Overall Score:** {overall_score}/100\n")
    for r in reports:
        lines.append(f"## {r['filename']}")
        lines.append(f"*{r['summary']}*")
        lines.append(f"**File Score:** {r['score']}/100")
        if r['issues']:
            lines.append("**Issues found:**")
            for it in r['issues']:
                lines.append(f"- {it}")
        else:
            lines.append("**No obvious issues found.**")
        lines.append("")  # blank line
    return "\n".join(lines)

def save_report_md(md_text, filename="pr_review_report.md"):
    try:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(md_text)
        return filename
    except Exception as e:
        return None

# ---------------------------
# Top-level interactive flow
# ---------------------------
def run_interactive_session():
    print("=== PR Review Agent ===")
    print("Enter a PR/MR URL (GitHub/GitLab/Bitbucket) to fetch changed files and analyze them.")
    print("If network fetch fails, you may paste the raw unified diff text instead.")
    print("Type 'QUIT' to exit.\n")

    inp = input("PR/MR URL (or type 'PASTE' to paste raw diff): ").strip()
    if inp.upper() == "QUIT":
        print("Exiting.")
        return
    file_entries = None
    source_url = None
    if inp.upper() == "PASTE":
        print("Paste the unified diff now (end with a single line containing only 'END'):")
        lines = []
        while True:
            try:
                l = input()
            except EOFError:
                break
            if l.strip() == "END":
                break
            lines.append(l)
        diff_text = "\n".join(lines)
        # Attempt to split diff into file parts by 'diff --git' headers
        splits = re.split(r"(?m)^diff --git ", diff_text)
        entries = []
        if len(splits) > 1:
            for part in splits[1:]:
                # part starts with "a/path b/path\n..."
                hdr_end = part.find("\n")
                hdr = part[:hdr_end]
                m = re.match(r"a/(.+) b/(.+)", hdr.strip())
                fname = m.group(2) if m else "unknown"
                patch = part[hdr_end+1:]
                entries.append({"filename": fname, "patch": patch})
        else:
            # fallback: one large patch
            entries = [{"filename": "pasted.diff", "patch": diff_text}]
        file_entries = entries
        source_url = "pasted-diff"
    else:
        # try to detect provider and fetch
        prov, ident = detect_provider_and_ident(inp)
        if not prov:
            print("Could not detect provider or URL format. You may paste raw diff instead (type PASTE).")
            return
        source_url = inp
        print(f"Detected provider: {prov}. Attempting to fetch PR changes...")
        if prov == "github":
            ent = fetch_github_pr_files(ident["owner"], ident["repo"], ident["number"])
            if not ent:
                print("Failed to fetch from GitHub API (possibly rate-limited or network blocked).")
                print("You can paste raw diff instead (type PASTE next run).")
                return
            file_entries = ent
        elif prov == "gitlab":
            ent = fetch_gitlab_mr_files(ident["project_path"], ident["iid"])
            if not ent:
                print("Failed to fetch from GitLab API (network blocked or project private).")
                return
            file_entries = ent
        elif prov == "bitbucket":
            ent = fetch_bitbucket_pr_diff(ident["workspace"], ident["repo"], ident["id"])
            if not ent:
                print("Failed to fetch from Bitbucket API (network blocked or private).")
                return
            file_entries = ent

    # Analyze
    print("Analyzing changed files...")
    reports, overall = analyze_pr_files(file_entries)
    md = format_feedback(reports, overall, source_url)
    print("\n--- Analysis Complete ---\n")
    print(f"Overall Score: {overall}/100\n")
    for r in reports:
        print(f"File: {r['filename']}  (Score: {r['score']}/100)")
        if r['issues']:
            for it in r['issues'][:10]:
                print("  -", it)
        else:
            print("  - No obvious issues found.")
        print()

    # Save report
    saved = save_report_md(md)
    if saved:
        print(f"Full Markdown report saved to: {saved}")
    else:
        print("Could not save report file (write error).")

    print("\nSuggestion: For better analysis, provide PR URL for public repositories or paste the diff text.\n")

# ---------------------------
# Entry point
# ---------------------------
if __name__ == "__main__":
    try:
        run_interactive_session()
    except KeyboardInterrupt:
        print("\nInterrupted. Exiting.")
