#!/usr/bin/env python3
"""GitHub -> Plane bridge.

Runs inside a GitHub Actions job and mirrors GitHub activity into a Plane
project (self-hosted Plane, reached through Cloudflare Access):

  issues opened          -> create a Plane work item (linked back to GitHub)
  issues edited          -> update the work item's title and description
  issues closed          -> move to a "completed" state (or "cancelled" when
                            the issue was closed as not planned)
  issues reopened        -> move back to the default "unstarted" state
  issue comment created  -> copy the comment onto the work item
  pull request opened /
  ready for review       -> work items it references move to "started" and
                            get a link to the PR
  pull request merged    -> work items it references move to "completed"
  workflow_dispatch      -> backfill: create work items for every open issue

A PR references a work item with its Plane key (e.g. KIRTASH-12) in the title,
body or branch name, or a GitHub issue with a closing keyword ("Fixes #12").

Standard library only, so it runs on any runner with Python 3.8+.
"""

import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

SOURCE = "github"


def env(name, default=None, required=True):
    value = os.environ.get(name, default)
    if required and not value:
        raise SystemExit(f"Missing required setting {name}")
    return value


class Plane:
    def __init__(self):
        base = env("PLANE_URL").rstrip("/")
        self.workspace = env("PLANE_WORKSPACE")
        self.project = env("PLANE_PROJECT_ID")
        self.root = f"{base}/api/v1/workspaces/{self.workspace}"
        self.headers = {
            "X-API-Key": env("PLANE_API_KEY"),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "plane-bridge",
        }
        cf_id = os.environ.get("CF_ACCESS_CLIENT_ID")
        cf_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
        if cf_id and cf_secret:
            self.headers["CF-Access-Client-Id"] = cf_id
            self.headers["CF-Access-Client-Secret"] = cf_secret
        self._states = None
        self._identifier = None

    # -- HTTP -------------------------------------------------------------
    def request(self, method, path, body=None, params=None, ok=(200, 201, 204)):
        url = self.root + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read()
        ctype = ""
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {}
            ctype = raw[:200].decode(errors="replace")
        if ctype or status not in ok:
            # Non-JSON usually means Cloudflare Access served its login page
            # (urllib follows the redirect, so it can even arrive as HTTP 200).
            hint = ""
            if ctype:
                hint = (" (looks like Cloudflare Access blocked the call: check the service"
                        " token secrets and that the Access app has a Service Auth policy)")
            elif status in (401, 403):
                hint = " (Plane rejected the PLANE_API_KEY secret)"
            raise RuntimeError(f"{method} {path} -> HTTP {status}{hint}: {payload or ctype}")
        return status, payload

    def proj(self, suffix=""):
        return f"/projects/{self.project}{suffix}"

    # -- Project metadata -------------------------------------------------
    @property
    def identifier(self):
        if self._identifier is None:
            _, data = self.request("GET", self.proj("/"))
            self._identifier = data["identifier"]
        return self._identifier

    @property
    def states(self):
        if self._states is None:
            _, data = self.request("GET", self.proj("/states/"))
            states = data.get("results", data) if isinstance(data, dict) else data
            self._states = sorted(states, key=lambda s: s.get("sequence", 0))
        return self._states

    @property
    def labels(self):
        """Plane label name (lower-case) -> id."""
        if getattr(self, "_labels", None) is None:
            _, data = self.request("GET", self.proj("/labels/"))
            items = data.get("results", data) if isinstance(data, dict) else data
            self._labels = {l["name"].strip().lower(): l["id"] for l in items}
        return self._labels

    def label_ids(self, github_labels):
        ids = []
        for gh in github_labels:
            name = LABEL_MAP.get(gh.strip().lower(), gh.strip().lower())
            if name in self.labels and self.labels[name] not in ids:
                ids.append(self.labels[name])
        return ids

    def state_for(self, group):
        """First state of a state group; for 'unstarted' prefer the default."""
        if group == "unstarted":
            for s in self.states:
                if s.get("default"):
                    return s["id"]
        for s in self.states:
            if s.get("group") == group:
                return s["id"]
        return None

    def group_of(self, state_id):
        for s in self.states:
            if s["id"] == state_id:
                return s.get("group")
        return None

    # -- Work items -------------------------------------------------------
    def find_by_external(self, external_id):
        status, data = self.request(
            "GET", self.proj("/issues/"),
            params={"external_id": external_id, "external_source": SOURCE},
            ok=(200, 404),
        )
        if status == 404:
            return None
        if isinstance(data, dict) and data.get("id"):
            return data
        for item in (data.get("results", []) if isinstance(data, dict) else []):
            if item.get("external_id") == external_id and item.get("external_source") == SOURCE:
                return item
        return None

    def find_by_key(self, sequence):
        status, data = self.request(
            "GET", f"/issues/{self.identifier}-{sequence}/", ok=(200, 404)
        )
        return data if status == 200 and data.get("id") else None

    def create(self, external_id, name, description_html, state=None, **extra):
        body = {
            "name": name[:255],
            "description_html": description_html,
            "external_id": external_id,
            "external_source": SOURCE,
        }
        if state:
            body["state"] = state
        body.update({k: v for k, v in extra.items() if v})
        status, data = self.request("POST", self.proj("/issues/"), body, ok=(200, 201, 409))
        if status == 409:  # already exists: Plane answers with its id
            return self.get(data["id"]), False
        return data, True

    def get(self, issue_id):
        _, data = self.request("GET", self.proj(f"/issues/{issue_id}/"))
        return data

    def update(self, issue_id, **fields):
        _, data = self.request("PATCH", self.proj(f"/issues/{issue_id}/"), fields)
        return data

    def move(self, item, group, protect=()):
        """Move to a state group unless the item already sits in a protected one."""
        current = self.group_of(item.get("state"))
        if current == group or current in protect:
            return False
        state = self.state_for(group)
        if not state:
            print(f"  ! project has no '{group}' state; skipped")
            return False
        self.update(item["id"], state=state)
        return True

    def add_link(self, issue_id, title, url):
        status, _ = self.request(
            "POST", self.proj(f"/issues/{issue_id}/links/"),
            {"title": title[:255], "url": url}, ok=(200, 201, 400, 409),
        )
        return status in (200, 201)  # 400/409: link already there

    def add_comment(self, issue_id, external_id, comment_html):
        status, _ = self.request(
            "POST", self.proj(f"/issues/{issue_id}/comments/"),
            {"comment_html": comment_html, "external_id": external_id, "external_source": SOURCE},
            ok=(200, 201, 409),
        )
        return status != 409


# GitHub label (lower-case) -> Plane label (lower-case)
LABEL_MAP = {
    "user story": "user story", "story": "user story", "user-story": "user story",
    "task": "task",
    "bug": "bug",
}


# -- Formatting -----------------------------------------------------------
def _inline(text):
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    return text


def md_to_html(text):
    """Enough markdown for GitHub issue forms: headings, lists, checkboxes, code."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    blocks = re.split(r"\n\s*\n", text)
    # Issue forms render empty optional fields as "### Field\n\n_No response_": drop both.
    kept = []
    for b in blocks:
        if b.strip() == "_No response_":
            if kept and kept[-1].lstrip().startswith("#"):
                kept.pop()
            continue
        kept.append(b)
    out, in_code = [], False
    for b in kept:
        lines = b.split("\n")
        if b.lstrip().startswith("```") or in_code:
            body = [l for l in lines if not l.strip().startswith("```")]
            out.append("<pre><code>" + html.escape("\n".join(body)) + "</code></pre>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", lines[0])
        if m and len(lines) == 1:
            level = min(len(m.group(1)) + 1, 6) if len(m.group(1)) < 3 else 3
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            continue
        if all(re.match(r"^\s*([-*]|\d+\.)\s", l) for l in lines if l.strip()):
            ordered = re.match(r"^\s*\d+\.", lines[0]) is not None
            items = []
            for l in lines:
                if not l.strip():
                    continue
                item = re.sub(r"^\s*([-*]|\d+\.)\s+", "", l)
                box = re.match(r"^\[([ xX])\]\s*(.*)$", item)
                if box:
                    item = ("☑ " if box.group(1).lower() == "x" else "☐ ") + box.group(2)
                items.append(f"<li>{_inline(item)}</li>")
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        out.append("<p>" + "<br>".join(_inline(l) for l in lines) + "</p>")
    return "".join(out)


PARENT_RE = re.compile(r"^#{1,6}\s*Parent story\s*\n+\s*(\S+)", re.I | re.M)


def parent_ref(issue):
    """'#12', '12' or 'KIRTASH-12' from the Task form's Parent story field."""
    m = PARENT_RE.search((issue.get("body") or "").replace("\r\n", "\n"))
    if not m or m.group(1) == "_No":
        return None
    return m.group(1)


def resolve_parent(plane, issue, repo):
    ref = parent_ref(issue)
    if not ref:
        return None
    m = re.fullmatch(r"#?(\d+)", ref)
    if m:
        item = plane.find_by_external(issue_external_id(repo, m.group(1)))
    else:
        m = re.fullmatch(rf"{re.escape(plane.identifier)}-(\d+)", ref, re.I)
        item = plane.find_by_key(m.group(1)) if m else None
    if not item:
        print(f"  ! parent story {ref} not found in Plane; left unlinked")
        return None
    return item["id"]


def issue_description(issue, repo):
    url = issue["html_url"]
    footer = (
        f'<p><em>Synced from <a href="{html.escape(url)}">{html.escape(repo)}#{issue["number"]}</a>'
        f' (opened by @{html.escape(issue["user"]["login"])}).</em></p>'
    )
    return md_to_html(issue.get("body")) + footer


def issue_external_id(repo, number):
    return f"{repo}#{number}"


def issue_title(issue, multi_repo):
    # The form's "[Story] / [Task] / [Bug]" prefix is redundant in Plane, where it's a label.
    title = re.sub(r"^\s*\[(story|user story|task|bug)\]\s*", "", issue["title"], flags=re.I) or issue["title"]
    return f"[{os.environ['GITHUB_REPOSITORY'].split('/')[1]}] {title}" if multi_repo else title


# -- Handlers -------------------------------------------------------------
def ensure_issue(plane, issue, repo, multi_repo):
    ext = issue_external_id(repo, issue["number"])
    item = plane.find_by_external(ext)
    if item:
        return item, False
    state = plane.state_for("completed") if issue.get("state") == "closed" else None
    labels = plane.label_ids(l["name"] for l in issue.get("labels", []))
    parent = resolve_parent(plane, issue, repo)
    item, created = plane.create(ext, issue_title(issue, multi_repo), issue_description(issue, repo),
                                 state, labels=labels, parent=parent)
    if created:
        plane.add_link(item["id"], f"GitHub {repo}#{issue['number']}", issue["html_url"])
    return item, created


def handle_issue(plane, event, repo, multi_repo):
    action, issue = event["action"], event["issue"]
    item, created = ensure_issue(plane, issue, repo, multi_repo)
    key = f"{plane.identifier}-{item.get('sequence_id')}"
    if created:
        print(f"Created {key} for {repo}#{issue['number']}")
    if action == "edited" and not created:
        fields = {"name": issue_title(issue, multi_repo)[:255],
                  "description_html": issue_description(issue, repo)}
        labels = plane.label_ids(l["name"] for l in issue.get("labels", []))
        current = item.get("labels") or []
        if any(l not in current for l in labels):
            fields["labels"] = list(dict.fromkeys(list(current) + labels))
        parent = resolve_parent(plane, issue, repo)
        if parent and parent != item.get("parent"):
            fields["parent"] = parent
        plane.update(item["id"], **fields)
        print(f"Updated {key}")
    elif action == "closed":
        group = "cancelled" if issue.get("state_reason") == "not_planned" else "completed"
        if plane.move(item, group):
            print(f"Moved {key} to {group}")
    elif action == "reopened":
        if plane.move(item, "unstarted", protect=("started",)):
            print(f"Moved {key} back to unstarted")


def handle_comment(plane, event, repo, multi_repo):
    issue, comment = event["issue"], event["comment"]
    if issue.get("pull_request"):
        print("Comment is on a pull request; skipped")
        return
    if comment["user"].get("type") == "Bot":
        print("Bot comment; skipped")
        return
    item, _ = ensure_issue(plane, issue, repo, multi_repo)
    body = md_to_html(comment.get("body")) + (
        f'<p><em>— @{html.escape(comment["user"]["login"])} on '
        f'<a href="{html.escape(comment["html_url"])}">GitHub</a></em></p>'
    )
    if plane.add_comment(item["id"], f"{repo}#comment-{comment['id']}", body):
        print(f"Copied comment {comment['id']} to {plane.identifier}-{item.get('sequence_id')}")


CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#(\d+)\b", re.I)


def referenced_items(plane, pr, repo):
    text = "\n".join([pr.get("title") or "", pr.get("body") or "", pr["head"].get("ref") or ""])
    items = {}
    key_re = re.compile(rf"\b{re.escape(plane.identifier)}-(\d+)\b", re.I)
    for seq in set(key_re.findall(text)):
        item = plane.find_by_key(seq)
        if item:
            items[item["id"]] = item
        else:
            print(f"  ! {plane.identifier}-{seq} not found in Plane")
    for number in set(CLOSING.findall(text)):
        item = plane.find_by_external(issue_external_id(repo, number))
        if item:
            items[item["id"]] = item
    return list(items.values())


def handle_pr(plane, event, repo):
    action, pr = event["action"], event["pull_request"]
    items = referenced_items(plane, pr, repo)
    if not items:
        print("PR references no Plane work items; nothing to do")
        return
    merged = action == "closed" and pr.get("merged")
    for item in items:
        key = f"{plane.identifier}-{item.get('sequence_id')}"
        if plane.add_link(item["id"], f"PR {repo}#{pr['number']}: {pr['title']}", pr["html_url"]):
            print(f"Linked PR #{pr['number']} to {key}")
        if merged:
            if plane.move(item, "completed", protect=("cancelled",)):
                print(f"Moved {key} to completed (PR merged)")
        elif action in ("opened", "reopened", "ready_for_review", "edited") and not pr.get("draft"):
            if plane.move(item, "started", protect=("completed", "cancelled")):
                print(f"Moved {key} to started (PR open)")


def github_get(path):
    token = env("GITHUB_TOKEN")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(api + path, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "plane-bridge",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def handle_backfill(plane, repo, multi_repo):
    created = page = 0
    while True:
        page += 1
        batch = github_get(f"/repos/{repo}/issues?state=open&per_page=100&page={page}")
        if not batch:
            break
        for issue in batch:
            if issue.get("pull_request"):
                continue
            _, new = ensure_issue(plane, issue, repo, multi_repo)
            created += new
    print(f"Backfill done: {created} work item(s) created")


def main():
    if not os.environ.get("PLANE_API_KEY"):
        print("PLANE_API_KEY is not available (fork PR or secret not set); skipping.")
        return 0
    event_name = env("GITHUB_EVENT_NAME")
    repo = env("GITHUB_REPOSITORY")
    multi_repo = os.environ.get("PLANE_MULTI_REPO", "").lower() in ("1", "true", "yes")
    with open(env("GITHUB_EVENT_PATH")) as fh:
        event = json.load(fh)
    plane = Plane()
    if event_name == "issues":
        handle_issue(plane, event, repo, multi_repo)
    elif event_name == "issue_comment":
        handle_comment(plane, event, repo, multi_repo)
    elif event_name in ("pull_request", "pull_request_target"):
        handle_pr(plane, event, repo)
    elif event_name == "workflow_dispatch":
        handle_backfill(plane, repo, multi_repo)
    else:
        print(f"Event {event_name} not handled")
    return 0


if __name__ == "__main__":
    sys.exit(main())
