"""Read attributed public commit repositories without requiring pull requests."""

import json
from datetime import datetime, timedelta, timezone
from itertools import batched
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from constellation_data import API, SCOPE, NoRedirect, RefreshError

REPOSITORY_LIMIT = 100  # GitHub GraphQL commitContributionsByRepository maximum.
SECOND = timedelta(seconds=1)
FIELDS = """
  commitContributionsByRepository(maxRepositories: 100) {
    repository {
      databaseId nameWithOwner visibility isPrivate isFork
      owner { login __typename }
      repositoryTopics(first: 20) { nodes { topic { name } } pageInfo { hasNextPage } }
    }
    contributions(first: 1) { totalCount }
  }
"""


def graph_query(opener, token, query):
    request = Request(
        f"{API}/graphql", json.dumps({"query": query}).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "ccamel-profile-constellations"},
    )
    try:
        with opener.open(request, timeout=30) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise RefreshError(f"Public commit history: GitHub returned HTTP {exc.code}") from None
    except (URLError, OSError, ValueError):
        raise RefreshError("Public commit history: could not read GitHub response") from None
    if data.get("errors") or not data.get("data", {}).get("user"):
        raise RefreshError("Public commit history: GitHub returned incomplete GraphQL data")
    return data["data"]["user"]


def windows(started, now):
    for year in range(started.year, now.year + 1):
        yield max(started, datetime(year, 1, 1, tzinfo=timezone.utc)), min(now, datetime(year + 1, 1, 1, tzinfo=timezone.utc) - SECOND)


def time_arg(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def commit_windows(query, limits):
    selections = "\n".join(
        f'w{i}: contributionsCollection(from: "{time_arg(start)}", to: "{time_arg(end)}") {{ {FIELDS} }}'
        for i, (start, end) in enumerate(limits)
    )
    results = query(f'{{ user(login: "{SCOPE}") {{ {selections} }} }}')
    for i, (start, end) in enumerate(limits):
        entries = results[f"w{i}"]["commitContributionsByRepository"]
        if not isinstance(entries, list) or len(entries) > REPOSITORY_LIMIT:
            raise RefreshError("Public commit history: malformed repository collection")
        if len(entries) == REPOSITORY_LIMIT:
            middle = start + SECOND * ((end - start) // SECOND // 2)
            if middle >= end:
                raise RefreshError("Public commit history: contribution window exceeds GitHub's repository limit")
            yield from commit_windows(query, [(start, middle), (middle + SECOND, end)])
        else:
            yield from entries


def public_commit_repos(token):
    """Public repositories in GitHub's profile commit index, back to account creation.

    GitHub applies profile attribution rules (linked identity and eligible
    branches/repositories). This is not a scan of arbitrary commit history.
    Non-public repositories and restricted contribution totals aren't retained.
    """
    opener = build_opener(NoRedirect())

    def query(body):
        return graph_query(opener, token, body)

    record = query(f'{{ user(login: "{SCOPE}") {{ createdAt }} }}')
    started = datetime.fromisoformat(record["createdAt"].replace("Z", "+00:00"))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if started > now or started.year < 2008:
        raise RefreshError("Public commit history: invalid account creation date")
    found = {}
    for batch in batched(windows(started, now), 3):
        for entry in commit_windows(query, batch):
            repo = entry["repository"]
            if repo["visibility"] != "PUBLIC" or repo["isPrivate"] is not False:
                continue
            topics = repo["repositoryTopics"]
            if topics["pageInfo"]["hasNextPage"] or entry["contributions"]["totalCount"] < 1:
                raise RefreshError("Public commit history: incomplete public repository record")
            found[repo["nameWithOwner"].lower()] = {
                "id": repo["databaseId"], "full_name": repo["nameWithOwner"],
                "visibility": "public", "private": False, "fork": repo["isFork"],
                "owner": {"login": repo["owner"]["login"], "type": repo["owner"]["__typename"]},
                "topics": [node["topic"]["name"] for node in topics["nodes"]],
            }
    return [found[key] for key in sorted(found)]
