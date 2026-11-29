
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request


API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "results-ci-auto-rerun",
}

RESULTS_REPO = "embeddings-benchmark/results"
MTEB_REPO = "embeddings-benchmark/mteb"


def extract_mteb_pr_numbers(body: str) -> list[int]:
    """Extract MTEB implementation PR numbers from a Results PR description."""
    pr_numbers = set()
    reference_context = False

    patterns = [
        r"github\.com/embeddings-benchmark/mteb/pull/(\d+)",
        r"\bembeddings-benchmark/mteb#(\d+)",
        r"\bmteb\s+PR\s+#?(\d+)\b",
    ]

    for line in body.splitlines():
        lowered = line.lower()

        if not line.strip():
            reference_context = False
            continue

        is_reference_line = "reference implementation" in lowered
        is_existing_pr_line = "existing pr" in lowered

        is_relevant = (
            is_reference_line
            or is_existing_pr_line
            or reference_context
        )

        if not is_relevant:
            reference_context = False
            continue

        for pattern in patterns:
            for match in re.findall(
                pattern,
                line,
                flags=re.IGNORECASE,
            ):
                pr_numbers.add(int(match))

        if is_reference_line or is_existing_pr_line or reference_context:
            for match in re.findall(r"(?<![\w/])#(\d+)\b", line):
                pr_numbers.add(int(match))

        reference_context = is_reference_line

    return sorted(pr_numbers)


def is_mteb_pr_merged(pr_number: int) -> bool:
    """Check whether an MTEB pull request has been merged."""
    url = (
        f"https://api.github.com/repos/{MTEB_REPO}"
        f"/pulls/{pr_number}/merge"
    )

    request = urllib.request.Request(
        url,
        headers=API_HEADERS,
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status == 204

    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise


def are_all_mteb_prs_merged(pr_numbers: list[int]) -> bool:
    """Check whether all linked MTEB implementation PRs are merged."""
    if not pr_numbers:
        return False

    return all(is_mteb_pr_merged(number) for number in pr_numbers)


def get_open_results_prs() -> list[dict]:
    """Retrieve all open pull requests from the Results repository."""
    all_prs = []
    page = 1

    while True:
        url = (
            f"https://api.github.com/repos/{RESULTS_REPO}/pulls"
            f"?state=open&per_page=100&page={page}"
        )

        request = urllib.request.Request(
            url,
            headers=API_HEADERS,
        )

        with urllib.request.urlopen(request, timeout=15) as response:
            prs = json.loads(response.read().decode("utf-8"))

        all_prs.extend(prs)

        if len(prs) < 100:
            break

        page += 1

    return all_prs


def find_results_prs_with_merged_implementations() -> list[dict]:
    """Find open Results PRs whose linked MTEB PRs are all merged."""
    eligible_prs = []

    for results_pr in get_open_results_prs():
        body = results_pr.get("body") or ""
        mteb_pr_numbers = extract_mteb_pr_numbers(body)

        if not mteb_pr_numbers:
            continue

        if not are_all_mteb_prs_merged(mteb_pr_numbers):
            continue

        eligible_prs.append(
            {
                "number": results_pr["number"],
                "title": results_pr["title"],
                "head_sha": results_pr["head"]["sha"],
                "head_ref": results_pr["head"]["ref"],
                "mteb_pr_numbers": mteb_pr_numbers,
            }
        )

    return eligible_prs


def get_mteb_pr_merged_at(pr_number: int) -> str | None:
    """Get the merge timestamp of an MTEB PR, or None if not merged."""
    url = (
        f"https://api.github.com/repos/{MTEB_REPO}"
        f"/pulls/{pr_number}"
    )

    request = urllib.request.Request(
        url,
        headers=API_HEADERS,
    )

    with urllib.request.urlopen(request, timeout=15) as response:
        pr_data = json.loads(response.read().decode("utf-8"))

    return pr_data.get("merged_at")


def get_latest_test_workflow_run(
    results_pr_number: int,
    head_ref: str,
) -> dict | None:
    """Get the latest Test workflow run associated with a Results PR."""
    params = urllib.parse.urlencode(
        {
            "event": "pull_request",
            "branch": head_ref,
            "per_page": 100,
        }
    )

    url = (
        f"https://api.github.com/repos/{RESULTS_REPO}"
        "/actions/workflows/test.yml/runs"
        f"?{params}"
    )

    request = urllib.request.Request(
        url,
        headers=API_HEADERS,
    )

    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8"))

    matching_runs = [
        run
        for run in data.get("workflow_runs", [])
        if any(
            pr.get("number") == results_pr_number
            for pr in run.get("pull_requests", [])
        )
    ]

    if not matching_runs:
        return None

    return max(
        matching_runs,
        key=lambda run: (
            run.get("run_started_at")
            or run.get("created_at")
            or ""
        ),
    )

def should_rerun_results_ci(
    results_pr_number: int,
    head_ref: str,
    mteb_pr_numbers: list[int],
    latest_run: dict | None = None,
) -> bool:
    """Determine whether Results CI needs rerunning after MTEB merges."""
    if not mteb_pr_numbers:
        return False

    merge_times = []

    for pr_number in mteb_pr_numbers:
        merged_at = get_mteb_pr_merged_at(pr_number)

        if merged_at is None:
            return False

        merge_times.append(merged_at)

    latest_merge_time = max(merge_times)

    if latest_run is None:
        latest_run = get_latest_test_workflow_run(
            results_pr_number,
            head_ref,
        )

    if latest_run is None:
        return False

    active_statuses = {
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "pending",
    }

    if latest_run.get("status") in active_statuses:
        return False

    run_started_at = (
        latest_run.get("run_started_at")
        or latest_run.get("created_at")
    )

    if run_started_at is None:
        return False

    return run_started_at < latest_merge_time


def rerun_workflow_run(run_id: int, token: str) -> bool:
    """Request a rerun of a Results GitHub Actions workflow."""
    url = (
        f"https://api.github.com/repos/{RESULTS_REPO}"
        f"/actions/runs/{run_id}/rerun"
    )

    headers = {
        **API_HEADERS,
        "Authorization": f"Bearer {token}",
    }

    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers=headers,
    )

    with urllib.request.urlopen(request, timeout=15) as response:
        return response.status == 201


def process_results_prs(token: str) -> list[int]:
    """Check eligible Results PRs and rerun outdated Test workflows."""
    rerun_pr_numbers = []

    eligible_prs = find_results_prs_with_merged_implementations()

    print(f"Found {len(eligible_prs)} eligible Results PR(s).")

    for results_pr in eligible_prs:
        pr_number = results_pr["number"]
        title = results_pr["title"]
        head_ref = results_pr["head_ref"]
        mteb_pr_numbers = results_pr["mteb_pr_numbers"]

        print(f"\nChecking Results PR #{pr_number}: {title}")
        print(f"Linked MTEB PRs: {mteb_pr_numbers}")

        latest_run = get_latest_test_workflow_run(
            pr_number,
            head_ref,
        )

        if latest_run is None:
            print("Skipping: No matching Test workflow run found.")
            continue

        if not should_rerun_results_ci(
            pr_number,
            head_ref,
            mteb_pr_numbers,
            latest_run=latest_run,
        ):
            print("Skipping: CI is already up to date or cannot be rerun.")
            continue

        run_id = latest_run["id"]

        if rerun_workflow_run(run_id, token):
            print(f"Successfully requested rerun of workflow {run_id}.")
            rerun_pr_numbers.append(pr_number)
        else:
            print(f"Rerun request was not successful for PR #{pr_number}.")

    return rerun_pr_numbers


def main() -> None:
    """Run the automatic Results CI rerun check."""
    token = os.environ.get("GITHUB_TOKEN")

    if not token:
        raise RuntimeError(
            "GITHUB_TOKEN environment variable is not configured."
        )

    rerun_prs = process_results_prs(token)

    print("\nFinished checking Results PRs.")
    print(f"Number of PRs with CI rerun requested: {len(rerun_prs)}")

    if rerun_prs:
        print(f"Results PR numbers: {rerun_prs}")


if __name__ == "__main__":
    main()
