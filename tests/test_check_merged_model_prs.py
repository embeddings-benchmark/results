
import json
from unittest.mock import patch
from urllib.error import HTTPError
from scripts.check_merged_model_prs import process_results_prs
from scripts.check_merged_model_prs import (
    extract_mteb_pr_numbers,
    is_mteb_pr_merged,
    are_all_mteb_prs_merged,
    get_open_results_prs,
    find_results_prs_with_merged_implementations,
    get_mteb_pr_merged_at,
    get_latest_test_workflow_run,
    should_rerun_results_ci,
    rerun_workflow_run,
)


# --------------------------------------------------
# MTEB PR extraction tests
# --------------------------------------------------

def test_extract_full_github_url():
    body = """
    The reference implementation is:
    https://github.com/embeddings-benchmark/mteb/pull/6020
    """
    assert extract_mteb_pr_numbers(body) == [6020]


def test_extract_full_github_url_same_line():
    body = """
    The reference implementation is https://github.com/embeddings-benchmark/mteb/pull/6020
    """
    assert extract_mteb_pr_numbers(body) == [6020]


def test_extract_organization_repository_reference():
    body = """
    - [ ] No, but there is an existing PR: embeddings-benchmark/mteb#6014
    """
    assert extract_mteb_pr_numbers(body) == [6014]


def test_extract_multiple_implementation_prs():
    body = """
    - [x] My model has a reference implementation in MTEB (#5926 and #5974, both merged)
    """
    assert extract_mteb_pr_numbers(body) == [5926, 5974]


def test_extract_mteb_pr_format():
    body = """
    - [x] My model has a reference implementation in MTEB (mteb PR 5846)
    """
    assert extract_mteb_pr_numbers(body) == [5846]


def test_ignore_unrelated_task_pr():
    body = """
    Results proposed in embeddings-benchmark/mteb#5845.

    - [x] My model has a reference implementation in MTEB (mteb PR 5846)
    """
    assert extract_mteb_pr_numbers(body) == [5846]


def test_ignore_unrelated_pr_references():
    body = """
    This submission is related to embeddings-benchmark/mteb#5845.
    See also #850 and #851.
    """
    assert extract_mteb_pr_numbers(body) == []


def test_remove_duplicate_pr_numbers():
    body = """
    - [x] My model has a reference implementation (#5926 and #5926)
    """
    assert extract_mteb_pr_numbers(body) == [5926]


def test_no_implementation_pr():
    body = """
    - [x] My model has a reference implementation in MTEB.
    """
    assert extract_mteb_pr_numbers(body) == []


# --------------------------------------------------
# Individual MTEB merge status tests
# --------------------------------------------------

def test_merged_pr():
    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.status = 204

        assert is_mteb_pr_merged(6014) is True


def test_unmerged_pr():
    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.side_effect = HTTPError(
            "https://api.github.com/example",
            404,
            "Not Found",
            {},
            None,
        )

        assert is_mteb_pr_merged(6020) is False


# --------------------------------------------------
# Multiple MTEB PR merge tests
# --------------------------------------------------

def test_all_prs_merged():
    with patch(
        "scripts.check_merged_model_prs.is_mteb_pr_merged",
        return_value=True,
    ):
        assert are_all_mteb_prs_merged([6014, 5926]) is True


def test_not_all_prs_merged():
    with patch(
        "scripts.check_merged_model_prs.is_mteb_pr_merged",
        side_effect=[True, False],
    ):
        assert are_all_mteb_prs_merged([6014, 6020]) is False


def test_empty_pr_list():
    assert are_all_mteb_prs_merged([]) is False


# --------------------------------------------------
# Retrieve open Results PRs tests
# --------------------------------------------------

def test_get_open_results_prs():
    mock_data = [
        {
            "number": 877,
            "title": "Add model results",
            "body": "Reference implementation: mteb PR 6014",
        }
    ]

    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            json.dumps(mock_data).encode("utf-8")
        )

        result = get_open_results_prs()

        assert len(result) == 1
        assert result[0]["number"] == 877


# --------------------------------------------------
# Find eligible Results PRs tests
# --------------------------------------------------

def test_find_results_prs_with_merged_implementations():
    mock_prs = [
        {
            "number": 877,
            "title": "Add model results",
            "body": "Reference implementation: mteb PR 6014",
            "head": {
                "sha": "abc123",
                "ref": "feature-branch",
            },
        },
        {
            "number": 878,
            "title": "Another model",
            "body": "No implementation PR linked",
            "head": {
                "sha": "def456",
                "ref": "another-branch",
            },
        },
    ]

    with (
        patch(
            "scripts.check_merged_model_prs.get_open_results_prs",
            return_value=mock_prs,
        ),
        patch(
            "scripts.check_merged_model_prs.are_all_mteb_prs_merged",
            return_value=True,
        ),
    ):
        result = find_results_prs_with_merged_implementations()

    assert len(result) == 1
    assert result[0]["number"] == 877
    assert result[0]["head_sha"] == "abc123"
    assert result[0]["head_ref"] == "feature-branch"
    assert result[0]["mteb_pr_numbers"] == [6014]


# --------------------------------------------------
# MTEB merge timestamp tests
# --------------------------------------------------

def test_get_mteb_pr_merged_at():
    mock_data = {
        "number": 6014,
        "merged_at": "2026-11-27T06:56:33Z",
    }

    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            json.dumps(mock_data).encode("utf-8")
        )

        result = get_mteb_pr_merged_at(6014)

        assert result == "2026-11-27T06:56:33Z"


def test_get_mteb_pr_merged_at_unmerged():
    mock_data = {
        "number": 6020,
        "merged_at": None,
    }

    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            json.dumps(mock_data).encode("utf-8")
        )

        result = get_mteb_pr_merged_at(6020)

        assert result is None


# --------------------------------------------------
# Latest Test workflow run tests
# --------------------------------------------------

def test_get_latest_test_workflow_run():
    mock_data = {
        "workflow_runs": [
            {
                "id": 100,
                "run_started_at": "2026-11-25T10:00:00Z",
                "created_at": "2026-11-25T10:00:00Z",
                "pull_requests": [{"number": 877}],
            },
            {
                "id": 200,
                "run_started_at": "2026-11-27T10:00:00Z",
                "created_at": "2026-11-27T10:00:00Z",
                "pull_requests": [{"number": 877}],
            },
        ]
    }

    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            json.dumps(mock_data).encode("utf-8")
        )

        result = get_latest_test_workflow_run(
            877,
            "feature-branch",
        )

        assert result["id"] == 200


def test_no_test_workflow_runs():
    mock_data = {"workflow_runs": []}

    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            json.dumps(mock_data).encode("utf-8")
        )

        assert get_latest_test_workflow_run(
            877,
            "feature-branch",
        ) is None


# --------------------------------------------------
# CI rerun decision tests
# --------------------------------------------------

def test_rerun_needed_when_ci_is_older_than_merge():
    with (
        patch(
            "scripts.check_merged_model_prs.get_mteb_pr_merged_at",
            return_value="2026-11-27T06:56:33Z",
        ),
        patch(
            "scripts.check_merged_model_prs.get_latest_test_workflow_run",
            return_value={
                "run_started_at": "2026-11-25T10:00:00Z",
            },
        ),
    ):
        assert should_rerun_results_ci(
            877,
            "feature-branch",
            [6014],
        ) is True


def test_rerun_not_needed_when_ci_is_newer_than_merge():
    with (
        patch(
            "scripts.check_merged_model_prs.get_mteb_pr_merged_at",
            return_value="2026-11-27T06:56:33Z",
        ),
        patch(
            "scripts.check_merged_model_prs.get_latest_test_workflow_run",
            return_value={
                "run_started_at": "2026-11-28T10:00:00Z",
            },
        ),
    ):
        assert should_rerun_results_ci(
            877,
            "feature-branch",
            [6014],
        ) is False


def test_rerun_not_needed_when_one_mteb_pr_is_unmerged():
    with patch(
        "scripts.check_merged_model_prs.get_mteb_pr_merged_at",
        side_effect=[
            "2026-11-27T06:56:33Z",
            None,
        ],
    ):
        assert should_rerun_results_ci(
            877,
            "feature-branch",
            [6014, 6020],
        ) is False


# --------------------------------------------------
# GitHub workflow rerun API test
# --------------------------------------------------

def test_rerun_workflow_run():
    with patch(
        "scripts.check_merged_model_prs.urllib.request.urlopen"
    ) as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value.status = 201

        result = rerun_workflow_run(12345, "test-token")

        assert result is True

        request = mock_urlopen.call_args[0][0]
        assert request.get_method() == "POST"
        assert request.full_url.endswith("/runs/12345/rerun")
def test_no_rerun_when_workflow_is_already_running():
    with (
        patch(
            "scripts.check_merged_model_prs.get_mteb_pr_merged_at",
            return_value="2026-11-27T06:56:33Z",
        ),
        patch(
            "scripts.check_merged_model_prs.get_latest_test_workflow_run",
            return_value={
                "status": "in_progress",
                "run_started_at": "2026-11-25T10:00:00Z",
            },
        ),
    ):
        assert should_rerun_results_ci(
            877,
            "feature-branch",
            [6014],
        ) is False

from unittest.mock import patch


@patch("scripts.check_merged_model_prs.rerun_workflow_run")
@patch("scripts.check_merged_model_prs.get_latest_test_workflow_run")
@patch("scripts.check_merged_model_prs.should_rerun_results_ci")
@patch("scripts.check_merged_model_prs.find_results_prs_with_merged_implementations")
def test_process_results_prs_reruns_eligible_pr(
    mock_find,
    mock_should_rerun,
    mock_get_run,
    mock_rerun,
):
    mock_find.return_value = [
        {
            "number": 877,
            "title": "Add model results",
            "head_ref": "feature-branch",
            "mteb_pr_numbers": [6014],
        }
    ]

    mock_should_rerun.return_value = True

    mock_get_run.return_value = {
        "id": 12345,
        "status": "completed",
    }

    mock_rerun.return_value = True

    result = process_results_prs("test-token")

    assert result == [877]
    mock_rerun.assert_called_once_with(12345, "test-token")


@patch("scripts.check_merged_model_prs.rerun_workflow_run")
@patch("scripts.check_merged_model_prs.should_rerun_results_ci")
@patch("scripts.check_merged_model_prs.find_results_prs_with_merged_implementations")
def test_process_results_prs_skips_up_to_date_pr(
    mock_find,
    mock_should_rerun,
    mock_rerun,
):
    mock_find.return_value = [
        {
            "number": 877,
            "title": "Add model results",
            "head_ref": "feature-branch",
            "mteb_pr_numbers": [6014],
        }
    ]

    mock_should_rerun.return_value = False

    result = process_results_prs("test-token")

    assert result == []
    mock_rerun.assert_not_called()
