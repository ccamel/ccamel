"""Discover public GitHub relationships independently of the display budget.

Roots: all owned works, all profile cards, all scope follows and current stars,
GitHub's public commit index, and the available public event timeline. Expand
owned originals and featured works by one contributor/fork hop. Compare stars
with followed work participants (including forkers and upstream owners),
within a three-year interest window; never crawl arbitrary follower networks.
Recent merged PRs and reviews enrich those sources; they are not a gate.
"""

import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

SCOPE = "ccamel"
SCOPE_NODE = f"@{SCOPE}"
API = "https://api.github.com"
PAGE = 100
REQUEST_BUDGET = 850  # Below the repository Actions token's 1,000 REST requests/hour.
LOGIN = r"[A-Za-z0-9_-]{1,39}(?:\[bot\])?"
REPO = rf"{LOGIN}/[A-Za-z0-9_.-]{{1,100}}"


class RefreshError(Exception):
    """A safe diagnostic containing no response data or credentials."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect())
        self.requests = 0
        self.lock = Lock()

    def get(self, path, operation, *, stars=False, missing=False, empty=False, **params):
        with self.lock:
            if self.requests >= REQUEST_BUDGET:
                raise RefreshError("Public discovery exceeded its REST request budget; nothing published")
            self.requests += 1
        headers = {
            "Accept": "application/vnd.github.star+json" if stars else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ccamel-profile-constellations",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        url = f"{API}{path}" + (f"?{urlencode(params)}" if params else "")
        try:
            with self.opener.open(Request(url, headers=headers), timeout=25) as response:
                if empty and response.status == 204:
                    return [], False
                return json.load(response), 'rel="next"' in response.headers.get("Link", "")
        except HTTPError as exc:
            if missing and exc.code == 404:
                return [], False  # Some public actors do not expose a star list.
            raise RefreshError(f"{operation}: GitHub returned HTTP {exc.code}") from None
        except (URLError, OSError, ValueError):
            raise RefreshError(f"{operation}: could not read GitHub response") from None


@dataclass(frozen=True, order=True)
class Edge:
    source: str
    target: str
    kind: str
    evidence: str = ""


@dataclass(frozen=True)
class Discovery:
    names: dict[str, str]
    edges: tuple[Edge, ...]
    topics: dict[str, tuple[str, ...]]
    featured: frozenset[str]
    bots: frozenset[str]
    owned: frozenset[str]
    stats: dict[str, int]


def public_name(repo):
    if repo["private"] is not False or repo.get("visibility") != "public":
        return None
    name = repo["full_name"]
    if not re.fullmatch(REPO, name) or name.split("/")[1] in {".", ".."}:
        raise RefreshError("Malformed public repository record")
    return name


def public_actor(user):
    if user is None or user["login"].lower() == "ghost":
        return None
    name = user["login"]
    if not re.fullmatch(LOGIN, name):
        raise RefreshError("Malformed public identity record")
    return f"@{name.lower()}"


def featured_names(template):
    match = re.search(r"^## Works & oddities\n(.*?)(?=^## |\Z)", template, re.M | re.S)
    names = set(re.findall(rf'<h3><a href="https://github\.com/({REPO})"', match[1])) if match else set()
    if not names:
        raise RefreshError("Could not discover the profile's featured works")
    return sorted(names, key=str.lower)


def pages(api, path, operation, *, row_id=lambda row: row["id"], missing=False, **params):
    seen = set()
    page = 1
    while True:
        rows, more = api.get(path, operation, page=page, per_page=PAGE, missing=missing and page == 1, **params)
        if not isinstance(rows, list) or len(rows) > PAGE or (more and len(rows) != PAGE) or (page > 1 and not rows):
            raise RefreshError(f"{operation}: incomplete result page")
        for row in rows:
            key = row_id(row)
            if key in seen:
                raise RefreshError(f"{operation}: results changed during pagination")
            seen.add(key)
            yield row
        if not more:
            return
        page += 1


def starred(api, login, since=None):
    rows = pages(
        api, f"/users/{quote(login, safe='')}/starred", "Public starred repositories", stars=True,
        missing=since is not None, sort="created", direction="desc", row_id=lambda row: row["repo"]["id"],
    )
    previous = None
    for row in rows:
        stamp = row["starred_at"]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp) or (previous and stamp > previous):
            raise RefreshError("Public starred repositories: missing or unsorted star dates")
        previous = stamp
        if since is not None and stamp < since:
            break
        if public_name(row["repo"]):
            yield row["repo"]


def pulls(api, qual, start, end):
    query = f"is:pr is:merged is:public -is:archived {qual} merged:{start}..{end}"
    data, more = api.get("/search/issues", "Public merged PR search", q=query, per_page=PAGE, page=1)
    if data["incomplete_results"] is not False:
        raise RefreshError("Public merged PR search: GitHub reported incomplete results")
    total = data["total_count"]
    if total > 1000:
        if start == end:
            raise RefreshError("Public merged PR search: one day exceeds GitHub's result window")
        middle = start + (end - start) // 2
        yield from pulls(api, qual, start, middle)
        yield from pulls(api, qual, middle + timedelta(days=1), end)
        return
    seen = set()
    for page in range(1, max(1, (total + PAGE - 1) // PAGE) + 1):
        if page > 1:
            data, more = api.get("/search/issues", "Public merged PR search", q=query, per_page=PAGE, page=page)
        expected = max(0, min(PAGE, total - (page - 1) * PAGE))
        if (
            data["incomplete_results"] is not False or data["total_count"] != total
            or len(data["items"]) != expected or more != (total > page * PAGE)
        ):
            raise RefreshError("Public merged PR search: incomplete or changing result window")
        for row in data["items"]:
            if row["id"] in seen:
                raise RefreshError("Public merged PR search: duplicate results across pages")
            seen.add(row["id"])
            if not row["pull_request"]["merged_at"]:
                raise RefreshError("Public merged PR search: expected a merged PR")
            yield row


class Findings:
    def __init__(self):
        self.names = {SCOPE_NODE: SCOPE}
        self.edges = {}
        self.topics = {}
        self.bots = set()

    def add(self, source, target, kind, evidence=""):
        if source is None or target is None or source == target:
            return
        key = source, target, kind
        edge = Edge(*key, evidence)
        if key not in self.edges or edge < self.edges[key]:
            self.edges[key] = edge

    def actor(self, user):
        key = public_actor(user)
        if key:
            self.names.setdefault(key, user["login"])
            if user.get("type") == "Bot" or key.endswith("[bot]"):
                self.bots.add(key)
        return key

    def repo(self, record):
        name = public_name(record)
        if name is None:
            return None
        key = name.lower()
        owner = self.actor(record["owner"])
        if owner != "@" + key.split("/")[0]:
            raise RefreshError("Public repository owner does not match its namespace")
        self.names.setdefault(key, name)
        topics = record.get("topics")
        if topics is not None:
            if not isinstance(topics, list) or not all(re.fullmatch(r"[a-z0-9-]{1,50}", t) for t in topics):
                raise RefreshError("Malformed public repository topics")
            self.topics[key] = tuple(sorted(set(topics) | set(self.topics.get(key, ()))))
        self.add(owner, key, "owns")
        return key


def repo_detail(api, name):
    if not re.fullmatch(REPO, name) or name.split("/")[1] in {".", ".."}:
        raise RefreshError("Unexpected repository name in public activity")
    data, _ = api.get(f"/repos/{name}", "Public repository metadata")
    public = public_name(data)
    if public is None or public.lower() != name.lower():
        raise RefreshError("Could not verify the public repository from a discovery source")
    return data


def work_neighbors(api, repo):
    name = repo["full_name"]
    contributors = list(pages(api, f"/repos/{name}/contributors", "Public commit contributors", empty=True))
    forks = list(pages(api, f"/repos/{name}/forks", "Public forks"))
    return name.lower(), contributors, forks


def peer_names(graph, following, work_roots):
    # A follow alone is insufficient to justify scanning a stranger's stars.
    # Require also a work tie: ownership of upstream work, a contribution,
    # a reviewed PR, or owning a fork of one of the root works.
    fork_owners = {"@" + edge.source.split("/")[0] for edge in graph.edges.values() if edge.kind == "fork" and edge.target in work_roots}
    work_people = set(fork_owners)
    for edge in graph.edges.values():
        if edge.kind in {"contributes", "pull"}:
            if edge.source == SCOPE_NODE:
                work_people.add("@" + edge.target.split("/")[0])
            else:
                work_people.add(edge.source)
        elif edge.kind == "review":
            work_people.update((edge.source, edge.target))
    return sorted((following & work_people) - {SCOPE_NODE})


def discover(api, template_text):
    from constellation_commits import public_commit_repos

    graph = Findings()
    stats = Counter()
    today = datetime.now(timezone.utc).date()
    with ThreadPoolExecutor(max_workers=4) as pool:
        user = f"/users/{SCOPE}"
        owned_task = pool.submit(lambda: list(pages(api, f"{user}/repos", "Public owned repositories", type="owner", sort="full_name")))
        stars_task = pool.submit(lambda: list(starred(api, SCOPE)))
        following_task = pool.submit(lambda: list(pages(api, f"{user}/following", "Public following list")))
        followers_task = pool.submit(lambda: list(pages(api, f"{user}/followers", "Public follower list")))
        commit_task = pool.submit(public_commit_repos, api.token)
        events_task = pool.submit(lambda: list(pages(api, f"{user}/events/public", "Public activity timeline")))

        owned = {key: row for row in owned_task.result() if (key := graph.repo(row)) is not None and key.startswith(SCOPE + "/")}
        if not owned:
            raise RefreshError("Public owned repositories: empty root list")
        curated = featured_names(template_text)
        detail_keys = sorted({row["full_name"] for row in owned.values() if row["fork"]} | {name for name in curated if name.lower() not in owned})
        details = {row["full_name"].lower(): row for row in pool.map(lambda name: repo_detail(api, name), detail_keys)}
        featured = {graph.repo(details.get(name.lower()) or owned[name.lower()]) for name in curated}
        for key in featured:
            graph.add(SCOPE_NODE, key, "featured")
        roots = {key: row for key, row in owned.items() if not row["fork"]}
        roots.update((key, details[key]) for key in featured if key in details)

        followers = {actor for row in followers_task.result() if (actor := graph.actor(row)) is not None}
        following = {actor for row in following_task.result() if (actor := graph.actor(row)) is not None}
        for actor in sorted(followers):
            graph.add(actor, SCOPE_NODE, "follow")
        for actor in sorted(following):
            graph.add(SCOPE_NODE, actor, "follow")
        scope_stars = {key for row in stars_task.result() if (key := graph.repo(row)) is not None}
        for repo in sorted(scope_stars):
            graph.add(SCOPE_NODE, repo, "star")
        commit_repos = {key for row in commit_task.result() if (key := graph.repo(row)) is not None}
        for repo in sorted(commit_repos):
            graph.add(SCOPE_NODE, repo, "contributes", "GitHub public commit history")

        for root, contributors, forks in pool.map(lambda repo: work_neighbors(api, repo), roots.values()):
            for row in contributors:
                graph.add(graph.actor(row), root, "contributes", "GitHub repository contributors")
            for row in forks:
                graph.add(graph.repo(row), root, "fork")
        for key, row in (owned | details).items():
            if row.get("parent") and public_name(row["parent"]):
                graph.add(key, graph.repo(row["parent"]), "fork")

        # Use events for a separately typed push, never to claim commit authorship.
        events = events_task.result()
        pushes = {row["repo"]["name"] for row in events if row["public"] is True and row["type"] == "PushEvent" and public_actor(row["actor"]) == SCOPE_NODE}
        start = today - timedelta(days=365)
        authored = list(pulls(api, f"author:{SCOPE}", start, today))
        reviewed = list(pulls(api, f"reviewed-by:{SCOPE} -author:{SCOPE}", start, today))
        in_works = list(pulls(api, f"user:{SCOPE} -author:{SCOPE}", start, today))
        pr_names = {row["repository_url"].removeprefix(f"{API}/repos/") for row in authored + reviewed + in_works}
        work_keys = sorted({name for name in pushes | pr_names if name.lower() not in graph.names}, key=str.lower)
        for repo in pool.map(lambda name: repo_detail(api, name), work_keys):
            graph.repo(repo)
        for name in sorted(pushes):
            graph.add(SCOPE_NODE, name.lower(), "push")
        for rows, from_review, scope_only in ((authored, False, True), (reviewed, True, False), (in_works, False, False)):
            for row in rows:
                actor = graph.actor(row["user"])
                if actor is None or (scope_only and actor != SCOPE_NODE):
                    continue
                name = row["repository_url"].removeprefix(f"{API}/repos/")
                key = name.lower()
                if not isinstance(row["number"], int) or row["number"] <= 0 or key not in graph.names:
                    raise RefreshError("Malformed public pull request evidence")
                evidence = f"{graph.names[key]}#{row['number']}"
                graph.add(actor, key, "pull", evidence)
                if from_review:
                    graph.add(SCOPE_NODE, actor, "review", evidence)

        peers = peer_names(graph, following, set(roots))
        since = (today - timedelta(days=1095)).isoformat() + "T00:00:00Z"
        for actor, stars in zip(peers, pool.map(lambda actor: list(starred(api, graph.names[actor], since)), peers)):
            for row in stars:
                key = row["full_name"].lower()
                if key in scope_stars and key.split("/")[0] not in {SCOPE, actor[1:]}:
                    graph.add(actor, key, "star")
        stats.update({
            "public_owned": len(owned), "featured": len(featured), "expanded_works": len(roots),
            "following": len(following), "followers": len(followers), "mutual_follows": len(followers & following),
            "scope_stars": len(scope_stars), "peer_star_lists": len(peers), "public_events": len(events),
            "commit_repos": len(commit_repos), "external_commit_repos": sum(not repo.startswith(SCOPE + "/") for repo in commit_repos),
            "merged_pr_results": len({row["id"] for row in authored + reviewed + in_works}),
            "shared_star_repos": len({edge.target for edge in graph.edges.values() if edge.kind == "star" and edge.source != SCOPE_NODE}),
            "rest_requests": api.requests,
        })
    return Discovery(graph.names, tuple(sorted(graph.edges.values())), graph.topics, frozenset(featured), frozenset(graph.bots), frozenset(roots.keys() & owned.keys()), dict(stats))
