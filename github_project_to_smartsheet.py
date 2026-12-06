#!/usr/bin/env python3
"""
Sync a GitHub Projects (v2) board into Smartsheet.

Creates (or updates) three sheets:
  * GitHub Issues          - every issue and draft issue on the project board
  * GitHub Pull Requests   - every pull request on the project board
  * GitHub Releases        - releases of every repository that appears on the board

Custom project fields (Status, Priority, Iteration, Size, dates, ...) are added as
extra columns automatically. Re-running the script updates rows in place: rows are
matched on the "Sync Key" column, changed rows are updated, new ones added, and rows
that are no longer on the board are deleted.

Optionally, on the first run, it can copy an existing Smartsheet folder that already
holds the sheets + "Open GitHub Issues" report + dashboard (--template-folder-id).
The copy's report and dashboard point at the copied sheets, which this script then
fills with data from the new project.

Tokens are read from environment variables, never from the command line:
  GITHUB_TOKEN      GitHub token with read access to the project and its repositories
  SMARTSHEET_TOKEN  Smartsheet API access token

Usage examples:
  python github_project_to_smartsheet.py --org Machnet-Medical-Robotics --project 9 --dry-run
  python github_project_to_smartsheet.py --org Machnet-Medical-Robotics --project 9 --folder-id 1234567890
"""

import argparse
import csv
import datetime as dt
import os
import sys
import time

try:
    import requests
except ImportError:
    sys.exit("This script needs the 'requests' package: python -m pip install requests")

GITHUB_GRAPHQL = "https://api.github.com/graphql"
GITHUB_REST = "https://api.github.com"
SMARTSHEET_BASES = {
    "us": "https://api.smartsheet.com/2.0",
    "eu": "https://api.smartsheet.eu/2.0",
    "au": "https://api.smartsheet.au/2.0",
}
MAX_CELL = 4000
SYNC_KEY = "Sync Key"

# --------------------------------------------------------------------------- GitHub

FIELD = "field { ... on ProjectV2FieldCommon { name } }"

PROJECT_QUERY = """
query($login: String!, $number: Int!, $after: String) {
  owner: %(root)s(login: $login) {
    projectV2(number: $number) {
      title
      url
      fields(first: 50) { nodes { ... on ProjectV2FieldCommon { name dataType } } }
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          type
          isArchived
          fieldValues(first: 50) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue { name %(field)s }
              ... on ProjectV2ItemFieldTextValue { text %(field)s }
              ... on ProjectV2ItemFieldDateValue { date %(field)s }
              ... on ProjectV2ItemFieldNumberValue { number %(field)s }
              ... on ProjectV2ItemFieldIterationValue { title %(field)s }
            }
          }
          content {
            ... on Issue {
              number title state stateReason url createdAt updatedAt closedAt
              author { login }
              assignees(first: 20) { nodes { login } }
              labels(first: 30) { nodes { name } }
              milestone { title }
              repository { nameWithOwner }
            }
            ... on PullRequest {
              number title state isDraft url createdAt updatedAt closedAt mergedAt
              reviewDecision baseRefName headRefName additions deletions
              author { login }
              assignees(first: 20) { nodes { login } }
              labels(first: 30) { nodes { name } }
              milestone { title }
              repository { nameWithOwner }
            }
            ... on DraftIssue {
              title createdAt updatedAt
              creator { login }
              assignees(first: 20) { nodes { login } }
            }
          }
        }
      }
    }
  }
}
"""

# Built-in project fields are already covered by the fixed columns.
CUSTOM_FIELD_TYPES = {"TEXT", "SINGLE_SELECT", "NUMBER", "DATE", "ITERATION"}


def github_graphql(token, query, variables):
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(5):
        r = requests.post(GITHUB_GRAPHQL, json={"query": query, "variables": variables},
                          headers=headers, timeout=60)
        if r.status_code in (502, 503, 504) or (r.status_code == 403 and "rate limit" in r.text.lower()):
            time.sleep(5 * 2 ** attempt)
            continue
        if r.status_code == 401:
            sys.exit("GitHub rejected the token (401). Check GITHUB_TOKEN.")
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            msgs = "; ".join(e.get("message", "") for e in data["errors"])
            sys.exit(f"GitHub GraphQL error: {msgs}\n"
                     "Hint: the token needs the 'read:project' scope (classic) or 'Projects: read' "
                     "(fine-grained), and SSO authorization for the organization.")
        return data["data"]
    sys.exit("GitHub API kept failing; try again later.")


def fetch_project(token, login, number, owner_type):
    query = PROJECT_QUERY % {"root": "organization" if owner_type == "org" else "user", "field": FIELD}
    items, after, project = [], None, None
    while True:
        data = github_graphql(token, query, {"login": login, "number": number, "after": after})
        project = (data.get("owner") or {}).get("projectV2")
        if not project:
            sys.exit(f"Project {number} not found for {owner_type} '{login}' (or the token cannot see it).")
        page = project["items"]
        items.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    fields = [(f["name"], f["dataType"]) for f in project["fields"]["nodes"]
              if f and f.get("dataType") in CUSTOM_FIELD_TYPES]
    return project["title"], project["url"], fields, items


def fetch_releases(token, repo):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = f"{GITHUB_REST}/repos/{repo}/releases?per_page=100"
    out = []
    while url:
        r = requests.get(url, headers=headers, timeout=60)
        if r.status_code in (403, 404):
            print(f"  ! cannot read releases of {repo} ({r.status_code}); skipping", file=sys.stderr)
            return []
        r.raise_for_status()
        out.extend(r.json())
        url = r.links.get("next", {}).get("url")
    return out


# --------------------------------------------------------------------------- rows

def day(ts):
    return ts[:10] if ts else None


def age_days(created, closed):
    if not created:
        return None
    start = dt.date.fromisoformat(created[:10])
    end = dt.date.fromisoformat(closed[:10]) if closed else dt.date.today()
    return (end - start).days


def logins(conn):
    return ", ".join(n["login"] for n in (conn or {}).get("nodes", []) if n)


def names(conn):
    return ", ".join(n["name"] for n in (conn or {}).get("nodes", []) if n)


def field_values(item):
    values = {}
    for fv in item["fieldValues"]["nodes"]:
        if not fv or not fv.get("field"):
            continue
        for key in ("name", "text", "date", "number", "title"):
            if key in fv:
                values[fv["field"]["name"]] = fv[key]
                break
    return values


ISSUE_COLUMNS = [
    ("Title", "TEXT_NUMBER"), ("Repository", "TEXT_NUMBER"), ("Number", "TEXT_NUMBER"),
    ("Type", "TEXT_NUMBER"), ("State", "TEXT_NUMBER"), ("State Reason", "TEXT_NUMBER"),
    ("Assignees", "TEXT_NUMBER"), ("Labels", "TEXT_NUMBER"), ("Milestone", "TEXT_NUMBER"),
    ("Author", "TEXT_NUMBER"), ("Created", "DATE"), ("Updated", "DATE"), ("Closed", "DATE"),
    ("Age (days)", "TEXT_NUMBER"), ("URL", "TEXT_NUMBER"),
]
PR_COLUMNS = [
    ("Title", "TEXT_NUMBER"), ("Repository", "TEXT_NUMBER"), ("Number", "TEXT_NUMBER"),
    ("State", "TEXT_NUMBER"), ("Draft", "CHECKBOX"), ("Review Decision", "TEXT_NUMBER"),
    ("Author", "TEXT_NUMBER"), ("Assignees", "TEXT_NUMBER"), ("Labels", "TEXT_NUMBER"),
    ("Milestone", "TEXT_NUMBER"), ("Base Branch", "TEXT_NUMBER"), ("Head Branch", "TEXT_NUMBER"),
    ("Additions", "TEXT_NUMBER"), ("Deletions", "TEXT_NUMBER"), ("Created", "DATE"),
    ("Updated", "DATE"), ("Merged", "DATE"), ("Closed", "DATE"), ("Age (days)", "TEXT_NUMBER"),
    ("URL", "TEXT_NUMBER"),
]
RELEASE_COLUMNS = [
    ("Release", "TEXT_NUMBER"), ("Repository", "TEXT_NUMBER"), ("Tag", "TEXT_NUMBER"),
    ("Published", "DATE"), ("Created", "DATE"), ("Draft", "CHECKBOX"), ("Prerelease", "CHECKBOX"),
    ("Author", "TEXT_NUMBER"), ("Assets", "TEXT_NUMBER"), ("URL", "TEXT_NUMBER"),
]


def project_columns(fields, fixed):
    """Custom project fields become extra columns (prefixed if a name clashes)."""
    taken = {c for c, _ in fixed} | {SYNC_KEY}
    cols, mapping = [], {}
    for name, dtype in fields:
        title = name if name not in taken else f"Project: {name}"
        taken.add(title)
        mapping[name] = title
        cols.append((title, "DATE" if dtype == "DATE" else "TEXT_NUMBER"))
    return cols, mapping


def build_item_rows(items, field_map, include_archived):
    issues, prs, repos = [], [], set()
    for item in items:
        if item.get("isArchived") and not include_archived:
            continue
        c = item.get("content") or {}
        extra = {field_map[k]: v for k, v in field_values(item).items() if k in field_map}
        repo = (c.get("repository") or {}).get("nameWithOwner")
        if repo:
            repos.add(repo)
        if item["type"] == "PULL_REQUEST":
            state = "MERGED" if c.get("mergedAt") else c.get("state")
            prs.append({
                "Title": c.get("title"), "Repository": repo, "Number": c.get("number"),
                "State": state, "Draft": bool(c.get("isDraft")),
                "Review Decision": c.get("reviewDecision"),
                "Author": (c.get("author") or {}).get("login"), "Assignees": logins(c.get("assignees")),
                "Labels": names(c.get("labels")), "Milestone": (c.get("milestone") or {}).get("title"),
                "Base Branch": c.get("baseRefName"), "Head Branch": c.get("headRefName"),
                "Additions": c.get("additions"), "Deletions": c.get("deletions"),
                "Created": day(c.get("createdAt")), "Updated": day(c.get("updatedAt")),
                "Merged": day(c.get("mergedAt")), "Closed": day(c.get("closedAt")),
                "Age (days)": age_days(c.get("createdAt"), c.get("closedAt")),
                "URL": c.get("url"), SYNC_KEY: c.get("url") or item["id"], **extra,
            })
        elif item["type"] in ("ISSUE", "DRAFT_ISSUE"):
            draft = item["type"] == "DRAFT_ISSUE"
            issues.append({
                "Title": c.get("title"), "Repository": repo, "Number": c.get("number"),
                "Type": "Draft" if draft else "Issue", "State": "DRAFT" if draft else c.get("state"),
                "State Reason": c.get("stateReason"), "Assignees": logins(c.get("assignees")),
                "Labels": names(c.get("labels")), "Milestone": (c.get("milestone") or {}).get("title"),
                "Author": ((c.get("creator") if draft else c.get("author")) or {}).get("login"),
                "Created": day(c.get("createdAt")), "Updated": day(c.get("updatedAt")),
                "Closed": day(c.get("closedAt")),
                "Age (days)": age_days(c.get("createdAt"), c.get("closedAt")),
                "URL": c.get("url"), SYNC_KEY: c.get("url") or f"draft:{item['id']}", **extra,
            })
        # REDACTED items (no access) are skipped.
    return issues, prs, sorted(repos)


def build_release_rows(releases_by_repo):
    rows = []
    for repo, releases in releases_by_repo.items():
        for rel in releases:
            rows.append({
                "Release": rel.get("name") or rel.get("tag_name"), "Repository": repo,
                "Tag": rel.get("tag_name"), "Published": day(rel.get("published_at")),
                "Created": day(rel.get("created_at")), "Draft": bool(rel.get("draft")),
                "Prerelease": bool(rel.get("prerelease")),
                "Author": (rel.get("author") or {}).get("login"), "Assets": len(rel.get("assets") or []),
                "URL": rel.get("html_url"), SYNC_KEY: rel.get("html_url") or f"release:{rel.get('id')}",
            })
    return rows


# --------------------------------------------------------------------------- Smartsheet

class Smartsheet:
    def __init__(self, token, base):
        self.base = base
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    def call(self, method, path, **kw):
        for attempt in range(6):
            r = self.s.request(method, self.base + path, timeout=120, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(min(60, 2 * 2 ** attempt))
                continue
            if not r.ok:
                sys.exit(f"Smartsheet {method} {path} failed: {r.status_code} {r.text[:500]}")
            return r.json() if r.content else {}
        sys.exit(f"Smartsheet {method} {path} kept failing (rate limit or server error).")


def container_path(kind, cid):
    return {"folder": f"/folders/{cid}", "workspace": f"/workspaces/{cid}", "home": ""}[kind]


def list_sheets(ss, kind, cid):
    if kind == "home":
        return ss.call("GET", "/sheets", params={"includeAll": "true"}).get("data", [])
    data = ss.call("GET", container_path(kind, cid))
    if "sheets" in data:
        return data["sheets"]
    # Newer API: paginated children endpoint.
    sheets, last_key = [], None
    while True:
        params = {"childrenResourceTypes": "sheets"}
        if last_key:
            params["lastKey"] = last_key
        page = ss.call("GET", container_path(kind, cid) + "/children", params=params)
        sheets += [d for d in page.get("data", []) if d.get("resourceType", "sheet") == "sheet"]
        last_key = page.get("lastKey")
        if not last_key:
            return sheets


def copy_template(ss, template_folder_id, kind, cid, new_name):
    body = {"destinationType": kind, "newName": new_name}
    if kind != "home":
        body["destinationId"] = int(cid)
    res = ss.call("POST", f"/folders/{template_folder_id}/copy", params={"include": "all"}, json=body)
    return res["result"]["id"]


def norm(v):
    if v is None or v == "" or v is False:  # an unchecked checkbox reads back as empty
        return ""
    if v is True:
        return "true"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)[:MAX_CELL]


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def sync_sheet(ss, kind, cid, name, columns, rows):
    columns = columns + [(SYNC_KEY, "TEXT_NUMBER")]
    match = [s for s in list_sheets(ss, kind, cid) if s["name"] == name]
    if match:
        sheet_id = match[0]["id"]
    else:
        body = {"name": name, "columns": [
            {"title": t, "type": ty, **({"primary": True} if i == 0 else {})}
            for i, (t, ty) in enumerate(columns)]}
        sheet_id = ss.call("POST", container_path(kind, cid) + "/sheets", json=body)["result"]["id"]
        print(f"  created sheet '{name}'")

    sheet = ss.call("GET", f"/sheets/{sheet_id}")
    existing_titles = {c["title"] for c in sheet["columns"]}
    # The sheet's primary column takes the title, whatever it is called, so don't add another one.
    missing = [(t, ty) for t, ty in columns[1:] if t not in existing_titles]
    if missing:
        n = len(sheet["columns"])
        ss.call("POST", f"/sheets/{sheet_id}/columns",
                json=[{"title": t, "type": ty, "index": n + i} for i, (t, ty) in enumerate(missing)])
        print(f"  added columns to '{name}': {', '.join(t for t, _ in missing)}")
        sheet = ss.call("GET", f"/sheets/{sheet_id}")

    col_id = {c["title"]: c["id"] for c in sheet["columns"]}
    col_title = {c["id"]: c["title"] for c in sheet["columns"]}
    primary = next(c["title"] for c in sheet["columns"] if c.get("primary"))

    existing = {}  # sync key -> (row id, {title: normalized value})
    stale = []
    for row in sheet.get("rows", []):
        vals = {col_title[c["columnId"]]: norm(c.get("value")) for c in row["cells"]}
        key = vals.get(SYNC_KEY)
        if key and key not in existing:
            existing[key] = (row["id"], vals)
        else:
            stale.append(row["id"])  # rows without a key (e.g. template data) or duplicates

    def cells(row, only_changed=None):
        out = []
        for title, value in row.items():
            if title not in col_id:
                continue
            if title == columns[0][0] and primary != title:
                continue
            if only_changed is not None and norm(value) == only_changed.get(title, ""):
                continue
            if only_changed is None and norm(value) == "":
                continue
            cell = {"columnId": col_id[title], "value": value if value is not None else "", "strict": False}
            if isinstance(value, str):
                cell["value"] = value[:MAX_CELL]
            if title == "URL" and value:
                cell["hyperlink"] = {"url": value}
            out.append(cell)
        return out

    to_add, to_update, seen = [], [], set()
    for row in rows:
        row = dict(row)
        # Whatever the first column of the sheet is called, it gets the item title.
        first = columns[0][0]
        row[primary] = row.get(first) or "(untitled)"
        key = norm(row[SYNC_KEY])
        if key in seen:
            continue
        seen.add(key)
        if key in existing:
            row_id, old = existing[key]
            changed = cells(row, only_changed=old)
            if changed:
                to_update.append({"id": row_id, "cells": changed})
        else:
            to_add.append({"toBottom": True, "cells": cells(row)})
    to_delete = stale + [rid for k, (rid, _) in existing.items() if k not in seen]

    for batch in chunks(to_add, 400):
        ss.call("POST", f"/sheets/{sheet_id}/rows", json=batch)
    for batch in chunks(to_update, 400):
        ss.call("PUT", f"/sheets/{sheet_id}/rows", json=batch)
    for batch in chunks(to_delete, 100):
        ss.call("DELETE", f"/sheets/{sheet_id}/rows",
                params={"ids": ",".join(map(str, batch)), "ignoreRowsNotFound": "true"})
    print(f"  '{name}': {len(to_add)} added, {len(to_update)} updated, {len(to_delete)} removed")
    return sheet.get("permalink")


# --------------------------------------------------------------------------- main

def write_csv(path, columns, rows):
    titles = [t for t, _ in columns] + [SYNC_KEY]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=titles, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    p = argparse.ArgumentParser(description="Sync a GitHub Projects (v2) board into Smartsheet sheets.")
    p.add_argument("--org", required=True, help="GitHub organization (or user, with --owner-type user)")
    p.add_argument("--project", type=int, required=True, help="Project number, e.g. 9")
    p.add_argument("--owner-type", choices=["org", "user"], default="org")
    p.add_argument("--include-archived", action="store_true", help="Also sync archived project items")
    p.add_argument("--extra-repo", action="append", default=[],
                   help="Also pull releases of this repo (owner/name); repeatable")
    dest = p.add_mutually_exclusive_group()
    dest.add_argument("--folder-id", help="Smartsheet folder to put the sheets in")
    dest.add_argument("--workspace-id", help="Smartsheet workspace to put the sheets in")
    p.add_argument("--template-folder-id",
                   help="First run only: copy this Smartsheet folder (sheets + report + dashboard) into "
                        "the destination and fill the copy")
    p.add_argument("--copy-name", help="Name for the copied folder (default: the GitHub project title)")
    p.add_argument("--issues-sheet", default="GitHub Issues")
    p.add_argument("--prs-sheet", default="GitHub Pull Requests")
    p.add_argument("--releases-sheet", default="GitHub Releases")
    p.add_argument("--region", choices=sorted(SMARTSHEET_BASES), default="us",
                   help="Smartsheet region of your account (app.smartsheet.eu -> eu)")
    p.add_argument("--dry-run", action="store_true",
                   help="Only read GitHub and write CSV files; do not touch Smartsheet")
    p.add_argument("--out", default="out", help="CSV folder for --dry-run (default: out)")
    a = p.parse_args()

    gh_token = os.environ.get("GITHUB_TOKEN")
    if not gh_token:
        sys.exit("Set the GITHUB_TOKEN environment variable first.")

    print(f"Reading GitHub project {a.org}/{a.project} ...")
    title, url, fields, items = fetch_project(gh_token, a.org, a.project, a.owner_type)
    print(f"  '{title}' ({url}): {len(items)} items, custom fields: "
          f"{', '.join(n for n, _ in fields) or 'none'}")

    issue_extra, issue_map = project_columns(fields, ISSUE_COLUMNS)
    pr_extra, pr_map = project_columns(fields, PR_COLUMNS)
    issues, _, repos = build_item_rows(items, issue_map, a.include_archived)
    _, prs, _ = build_item_rows(items, pr_map, a.include_archived)
    repos = sorted(set(repos) | set(a.extra_repo))

    print(f"Reading releases of {len(repos)} repositories ...")
    releases = build_release_rows({r: fetch_releases(gh_token, r) for r in repos})
    print(f"  {len(issues)} issues, {len(prs)} pull requests, {len(releases)} releases")

    sheets = [
        (a.issues_sheet, ISSUE_COLUMNS + issue_extra, issues),
        (a.prs_sheet, PR_COLUMNS + pr_extra, prs),
        (a.releases_sheet, RELEASE_COLUMNS, releases),
    ]

    if a.dry_run:
        os.makedirs(a.out, exist_ok=True)
        for name, cols, rows in sheets:
            path = os.path.join(a.out, f"{name}.csv")
            write_csv(path, cols, rows)
            print(f"  wrote {path}")
        print("Dry run: Smartsheet was not changed.")
        return

    ss_token = os.environ.get("SMARTSHEET_TOKEN")
    if not ss_token:
        sys.exit("Set the SMARTSHEET_TOKEN environment variable first.")
    ss = Smartsheet(ss_token, os.environ.get("SMARTSHEET_API_BASE") or SMARTSHEET_BASES[a.region])

    kind, cid = ("folder", a.folder_id) if a.folder_id else \
                ("workspace", a.workspace_id) if a.workspace_id else ("home", None)
    if a.template_folder_id:
        new_id = copy_template(ss, a.template_folder_id, kind, cid, a.copy_name or title)
        print(f"Copied template folder -> new folder id {new_id}")
        print(f"  Use --folder-id {new_id} (without --template-folder-id) on later runs.")
        kind, cid = "folder", new_id

    print("Writing to Smartsheet ...")
    for name, cols, rows in sheets:
        link = sync_sheet(ss, kind, cid, name, cols, rows)
        if link:
            print(f"  {name}: {link}")
    print("Done.")


if __name__ == "__main__":
    main()
