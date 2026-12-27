#!/usr/bin/env python3
"""List issues of an open Gitea project board, pick them, and write them as
markdown into .context/issues/ so they can be loaded into a Claude session
(e.g. `@.context/issues/issue-47.md`).

If the repo has one open project, it is used. If it has several, you pick one.

Commands:
  projects            list open projects
  list                list open issues of the chosen project, with status column
  lsprogress (lsp)    same, only issues in the Progress column
  pick                choose issues interactively, write markdown
  show <number>...    write given issues to .context/issues/
  show-context        list files in .context/issues/ (--full prints their content)
  clean-context       delete all files in .context/issues/

Env:
  ISSUE_REPO      OWNER/REPO                    (default: garrett/wafb)
  ISSUE_HOST      Gitea base URL                (default: https://git.lattuga.net)
  ISSUE_PROJECT   project id, skips the project choice (default: none)
  GITEA_TOKEN     API token                     (default: token for ISSUE_HOST in ~/.config/tea/config.yml)
  ISSUE_INSECURE  1 = skip TLS verification     (default: 0)

Needs only python3 (stdlib). The token is read from the same config tea-cli
uses, so nothing is stored in this repo. Project boards are read from the
public web pages (Gitea 1.22 has no REST API for projects).
"""

import argparse
import html
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HOST = os.environ.get("ISSUE_HOST", "https://git.lattuga.net").rstrip("/")
REPO = os.environ.get("ISSUE_REPO", "garrett/wafb")
FORCED_PROJECT = os.environ.get("ISSUE_PROJECT", "")
INSECURE = os.environ.get("ISSUE_INSECURE", "0") == "1"
TEA_CFG = os.path.expanduser("~/.config/tea/config.yml")
PROGRESS = "Progress"


def die(msg):
    sys.stderr.write(msg + "\n")
    sys.exit(1)


def out_dir():
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        root = os.getcwd()
    return os.path.join(root, ".context", "issues")


def load_token():
    if os.environ.get("GITEA_TOKEN"):
        return os.environ["GITEA_TOKEN"]
    try:
        with open(TEA_CFG, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        die(f"no GITEA_TOKEN set and cannot read {TEA_CFG}")
    # Each login block starts with "- name:"; use the block whose url matches HOST.
    for block in re.split(r"\n(?=\s*- name:)", text):
        url = re.search(r"^\s*url:\s*(\S+)", block, re.M)
        tok = re.search(r"^\s*token:\s*(\S+)", block, re.M)
        if url and tok and url.group(1).rstrip("/") == HOST:
            return tok.group(1)
    die(f"no token for {HOST} in {TEA_CFG}; set GITEA_TOKEN")


TOKEN = None
CTX = ssl._create_unverified_context() if INSECURE else ssl.create_default_context()


def fetch(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=30) as r:
            return r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        die(f"HTTP {e.code} for {url}: {e.reason}")
    except urllib.error.URLError as e:
        die(f"cannot reach {HOST}: {e.reason} (try ISSUE_INSECURE=1 if the certificate is not trusted)")


def api(path, params=None):
    global TOKEN
    if TOKEN is None:
        TOKEN = load_token()
    url = f"{HOST}/api/v1/repos/{REPO}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return json.loads(fetch(url, {"Authorization": "token " + TOKEN, "Accept": "application/json"}))


def api_all(path, params):
    out, page = [], 1
    while True:
        batch = api(path, {**params, "limit": 50, "page": page})
        out.extend(batch)
        if len(batch) < 50:
            return out
        page += 1


def strip_tags(fragment):
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


# ---------- projects (public web pages) ----------

def open_projects():
    """Return [(id, title)] of open projects, from the public projects page."""
    found, seen = [], set()
    pattern = re.compile(r'href="/' + re.escape(REPO) + r'/projects/(\d+)"[^>]*>\s*(.*?)\s*</a>', re.S)
    for page in range(1, 21):
        page_html = fetch(f"{HOST}/{REPO}/projects?state=open&page={page}")
        new = 0
        for m in pattern.finditer(page_html):
            pid = int(m.group(1))
            if pid in seen:
                continue
            seen.add(pid)
            new += 1
            found.append((pid, strip_tags(m.group(2))))
        if new == 0:
            break
    return found


def board_columns(pid):
    """[(column title, [issue numbers])] for a project board, in column order."""
    page_html = fetch(f"{HOST}/{REPO}/projects/{pid}")
    columns = []
    for block in re.split(r'<div class="project-column"', page_html)[1:]:
        m = re.search(r'project-column-title-label">(.*?)</', block, re.S)
        title = strip_tags(m.group(1)) if m else "?"
        nums = []
        for n in re.findall(r"/" + re.escape(REPO) + r"/issues/(\d+)", block):
            if int(n) not in nums:
                nums.append(int(n))
        columns.append((title, nums))
    return columns


def choose_project():
    projects = open_projects()
    if not projects:
        die(f"no open projects in {REPO}")
    if FORCED_PROJECT:
        match = [p for p in projects if str(p[0]) == FORCED_PROJECT]
        if not match:
            die(f"project {FORCED_PROJECT} is not an open project of {REPO}")
        return match[0]
    if len(projects) == 1:
        return projects[0]
    for idx, (pid, title) in enumerate(projects, 1):
        print(f"{idx:3d}) project #{pid}  {title}")
    if not sys.stdin.isatty():
        die("several open projects; set ISSUE_PROJECT=<id> or run from a terminal")
    sel = input("Pick a project number: ").strip()
    if not sel.isdigit() or not (1 <= int(sel) <= len(projects)):
        die(f"bad choice: {sel}")
    return projects[int(sel) - 1]


def open_board_issues():
    """Open issues on the chosen project board, in board order, each with its column as 'status'."""
    pid, title = choose_project()
    columns = board_columns(pid)
    by_number = {i["number"]: i for i in api_all("issues", {"state": "open", "type": "issues"})}
    issues = []
    for col_title, numbers in columns:
        for n in numbers:
            if n in by_number:
                issue = by_number[n]
                issue["status"] = col_title
                issues.append(issue)
    if not issues:
        die(f"project #{pid} ({title}) has no open issues")
    print(f"# project #{pid}: {title}", file=sys.stderr)
    return issues


def status_of(number):
    """Column title of the issue on any open project board, '' if on none."""
    for pid, _ in open_projects():
        for col_title, numbers in board_columns(pid):
            if number in numbers:
                return col_title
    return ""


# ---------- output ----------

def assignees(i):
    return ", ".join(a["login"] for a in (i.get("assignees") or []))


def labels(i):
    return ", ".join(l["name"] for l in (i.get("labels") or []))


def cmd_projects(_args):
    projects = open_projects()
    if not projects:
        die(f"no open projects in {REPO}")
    for pid, title in projects:
        print(f"#{pid}\t{title}")


def cmd_list(_args, only_status=None):
    for i in open_board_issues():
        if only_status and i["status"].lower() != only_status.lower():
            continue
        print(f"#{i['number']}\t{i['status']}\t{i['title']}\t[{assignees(i)}]\t{{{labels(i)}}}")


def cmd_lsprogress(args):
    cmd_list(args, only_status=PROGRESS)


def write_issue(number):
    i = api(f"issues/{number}")
    i["status"] = status_of(number)
    comments = api_all(f"issues/{number}/comments", {})
    directory = out_dir()
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"issue-{number}.md")
    lines = [
        f"# #{i['number']} {i['title']}",
        "",
        f"- url: {i.get('html_url', '')}",
        f"- state: {i.get('state', '')}",
        f"- author: {(i.get('user') or {}).get('login', '')}",
        f"- status: {i['status']}",
        f"- labels: {labels(i)}",
        f"- assignees: {assignees(i)}",
        f"- updated: {i.get('updated_at', '')}",
        "",
        "## Body",
        "",
        (i.get("body") or "_no body_").rstrip(),
        "",
    ]
    if comments:
        lines += ["## Comments", ""]
        for c in comments:
            lines += [f"### {(c.get('user') or {}).get('login', '')} at {c.get('created_at', '')}", "",
                      (c.get("body") or "").rstrip(), ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def cmd_show(args):
    for n in args.numbers:
        if not n.isdigit():
            die(f"not an issue number: {n}")
        print(write_issue(int(n)))


def cmd_pick(_args):
    issues = open_board_issues()
    for idx, i in enumerate(issues, 1):
        print(f"{idx:3d}) #{i['number']}  [{i['status']}]  {i['title']}  [{assignees(i)}]")
    if not sys.stdin.isatty():
        die("pick needs a terminal; use show <number> instead")
    sel = input("Pick numbers (space separated, e.g. 1 3, or 'all'): ").split()
    if sel == ["all"]:
        chosen = issues
    else:
        chosen = []
        for s in sel:
            if not s.isdigit() or not (1 <= int(s) <= len(issues)):
                die(f"bad choice: {s}")
            chosen.append(issues[int(s) - 1])
    if not chosen:
        die("nothing picked")
    for i in chosen:
        print(write_issue(i["number"]))


def context_files():
    directory = out_dir()
    if not os.path.isdir(directory):
        return directory, []
    return directory, sorted(
        f for f in os.listdir(directory) if f.endswith(".md") and os.path.isfile(os.path.join(directory, f))
    )


def cmd_show_context(args):
    directory, files = context_files()
    if not files:
        die(f"no context files in {directory}")
    for name in files:
        path = os.path.join(directory, name)
        if args.full:
            with open(path, encoding="utf-8") as f:
                print(f"===== {path}\n{f.read().rstrip()}\n")
        else:
            print(f"{path}\t{os.path.getsize(path)} bytes")


def cmd_clean_context(_args):
    directory, files = context_files()
    for name in files:
        os.remove(os.path.join(directory, name))
    print(f"removed {len(files)} file(s) from {directory}")


def main():
    parser = argparse.ArgumentParser(description="Gitea project board issues -> .context/issues/*.md")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("projects", help="list open projects").set_defaults(func=cmd_projects)
    sub.add_parser("list", help="list open issues of the chosen project").set_defaults(func=cmd_list)
    sub.add_parser("lsprogress", aliases=["lsp"], help="only issues in the Progress column").set_defaults(func=cmd_lsprogress)
    sub.add_parser("pick", help="choose issues, write markdown").set_defaults(func=cmd_pick)
    p_show = sub.add_parser("show", help="write given issues to markdown")
    p_show.add_argument("numbers", nargs="+", metavar="number")
    p_show.set_defaults(func=cmd_show)
    p_ctx = sub.add_parser("show-context", help="list context files; --full prints them")
    p_ctx.add_argument("--full", action="store_true", help="print file contents")
    p_ctx.set_defaults(func=cmd_show_context)
    sub.add_parser("clean-context", help="delete all context files").set_defaults(func=cmd_clean_context)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
