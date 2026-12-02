"""Real ResultCache regression; metadata/synthetic scores only, no model or media."""
from pathlib import Path
import importlib.util

import mteb
import pandas as pd
import pytest
from mteb.cache import ResultCache
from mteb.results import TaskResult


@pytest.fixture(params=["legacy", "experiment_columns"])
def comment(tmp_path, monkeypatch, request):
    path = Path(__file__).parents[1] / "scripts/create_pr_results_comment.py"
    spec = importlib.util.spec_from_file_location("pr_results_comment_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "repo_path", tmp_path)
    monkeypatch.setattr(module, "cache", ResultCache(tmp_path))
    to_dataframe = module.BenchmarkResults.to_dataframe

    def dataframe_api(results, *args, **kwargs):
        frame = to_dataframe(results, *args, **kwargs)
        if kwargs.get("include_model_revision") and kwargs.get("format", "wide") == "wide":
            assert isinstance(frame.columns, pd.MultiIndex)
            if request.param == "legacy" and "experiment_id" in frame.columns.names:
                columns = frame.columns.droplevel("experiment_id")
                assert columns.is_unique
                frame.columns = columns
            elif request.param == "experiment_columns" and "experiment_id" not in frame.columns.names:
                frame.columns = pd.MultiIndex.from_tuples(
                    [(*column, "fixture-experiment") for column in frame.columns],
                    names=[*frame.columns.names, "experiment_id"],
                )
        return frame

    monkeypatch.setattr(module.BenchmarkResults, "to_dataframe", dataframe_api)
    return module


def add_result(comment, score, *, frames=None, name="sentence-transformers/all-MiniLM-L6-v2", revision="a" * 40):
    task = mteb.get_task("RAVDESSVClassification")
    meta = mteb.get_model_meta(name).model_copy(update={
        "revision": revision,
        "experiment_kwargs": None if frames is None else {
            "cache_dir": "/tmp/public-cache", "video_frame_pooling": "mean", "video_num_frames": frames
        },
    })
    result = TaskResult(
        task_name=task.metadata.name, dataset_revision=task.metadata.dataset["revision"],
        mteb_version="2.27.22", evaluation_time=None, scores={"test": [{
            "main_score": score, "accuracy": score, "hf_subset": "default", "languages": ["eng-Latn"]
        }]},
    )
    path = comment.cache.save_to_cache(result, meta, encode_kwargs={}, evaluated_splits={"test": ["default"]})
    # Public helper returns None in some releases: derive the same public path.
    path = comment.cache.get_task_result_path(model_name=meta, task_name=task.metadata.name)
    return task, meta, path


def test_experiment_only_result_with_text_references(comment):
    task, meta, path = add_result(comment, 0.65, frames=8)
    changes = comment.extract_new_models_and_tasks([str(path.relative_to(comment.repo_path))])
    assert list(changes) == [meta]
    frame, _, _ = comment.create_comparison_table(meta, [task], comment.REFERENCE_MODELS, [meta.name])
    assert frame.loc[frame.task_name == task.metadata.name, meta.name].item() == 0.65
    assert "video_num_frames=8" in comment.generate_markdown_content(changes, comment.REFERENCE_MODELS)


def test_changed_variants_are_not_collapsed_or_averaged(comment):
    task, default, _ = add_result(comment, 0.1)
    _, first, p1 = add_result(comment, 0.65, frames=8)
    _, second, p2 = add_result(comment, 0.95, frames=16)
    changes = comment.extract_new_models_and_tasks([str(p.relative_to(comment.repo_path)) for p in [p1, p2]])
    assert len(changes) == 2
    for meta, expected in [(first, 0.65), (second, 0.95)]:
        frame, _, _ = comment.create_comparison_table(meta, [task], [], [meta.name])
        assert frame.loc[frame.task_name == task.metadata.name, meta.name].item() == expected
    # The existing default-result route is unchanged.
    frame, _, _ = comment.create_comparison_table(default, [task], [], [default.name])
    assert frame.loc[frame.task_name == task.metadata.name, default.name].item() == 0.1


def test_maximum_retains_competitor_experiment_identity(comment):
    task, meta, _ = add_result(comment, 0.65, frames=8)
    other = "intfloat/multilingual-e5-large"
    add_result(comment, 0.2, name=other)
    add_result(comment, 0.7, frames=16, name=other)
    frame, higher, _ = comment.create_comparison_table(meta, [task], [], [meta.name])
    row = frame.loc[frame.task_name == task.metadata.name].iloc[0]
    assert row["Max result"] == 0.7
    assert "video_num_frames=16" in row["Model with max result"]
    assert higher == []


def test_default_multiple_revisions_keep_existing_columns(comment):
    task, first, _ = add_result(comment, 0.1)
    _, second, _ = add_result(comment, 0.3, revision="b" * 40)
    frame, _, _ = comment.create_comparison_table(first, [task], [], [first.name])
    row = frame.loc[frame.task_name == task.metadata.name].iloc[0]
    assert row[f"{first.name}__{first.revision}"] == 0.1
    assert row[f"{second.name}__{second.revision}"] == 0.3
