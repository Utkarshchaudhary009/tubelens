#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone


def run_gh(args, check=True):
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gh exited {result.returncode}")
    return result


def gh_ndjson(endpoint):
    out = run_gh(["api", "--paginate", "--jq", ".[]", endpoint]).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def already_requested(repo, number):
    for comment in gh_ndjson(f"repos/{repo}/issues/{number}/comments?per_page=100"):
        login = ((comment.get("user") or {}).get("login") or "").lower()
        body = (comment.get("body") or "").lower()
        if login.startswith("coderabbitai") or "@coderabbitai review" in body:
            return True
    for review in gh_ndjson(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
        login = ((review.get("user") or {}).get("login") or "").lower()
        if login.startswith("coderabbitai"):
            return True
    return False


def owned_repos(owner):
    repos = gh_ndjson("user/repos?per_page=100")
    names = {
        repo["full_name"]
        for repo in repos
        if repo["owner"]["login"].lower() == owner.lower()
        and not repo.get("archived")
        and not repo.get("fork")
        and (repo.get("permissions") or {}).get("push", False)
    }
    return sorted(names)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", default=os.environ.get("GITHUB_REPOSITORY_OWNER", ""))
    parser.add_argument("--lookback-hours", type=float, default=72)
    parser.add_argument("--min-age-seconds", type=int, default=90)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.owner:
        parser.error("--owner or GITHUB_REPOSITORY_OWNER is required")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=args.lookback_hours)
    newest = now - timedelta(seconds=args.min_age_seconds)
    commented = 0
    errors = 0

    for repo in owned_repos(args.owner):
        try:
            prs = gh_ndjson(f"repos/{repo}/pulls?state=open&per_page=100")
        except Exception as exc:
            print(f"skip repo {repo}: {exc}", file=sys.stderr)
            errors += 1
            continue
        for pr in prs:
            created = parse_ts(pr["created_at"])
            if created < cutoff or created > newest:
                continue
            number = pr["number"]
            try:
                if already_requested(repo, number):
                    continue
                if args.dry_run:
                    print(f"would comment: {repo}#{number} {pr.get('title', '')}")
                else:
                    run_gh(
                        [
                            "pr",
                            "comment",
                            str(number),
                            "--repo",
                            repo,
                            "--body",
                            "@coderabbitai review",
                        ]
                    )
                    print(f"commented: {repo}#{number} {pr.get('title', '')}")
                commented += 1
            except Exception as exc:
                print(f"skip {repo}#{number}: {exc}", file=sys.stderr)
                errors += 1

    label = "would-comment" if args.dry_run else "commented"
    print(f"done: {commented} {label}, {errors} error(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
