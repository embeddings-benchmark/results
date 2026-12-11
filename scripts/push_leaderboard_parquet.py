#!/usr/bin/env python
"""Build the leaderboard dataset from all results and push it to the Hugging Face Hub.

This used to call ``BenchmarkResults._to_dataset()``, which goes
python lists -> pandas -> polars -> ``Dataset.from_polars`` for ~8M rows. Together with the
loaded results this needed more than the ~14 GB of a GitHub runner, so the runner got
OOM-killed and the job hung for 50 minutes.

Here the rows are built directly as compact polars frames (one per model, categorical
columns) while the loaded results are released model by model. The frame is then written to
parquet and loaded memory-mapped, so nothing is expanded to full strings in RAM.
"""
from __future__ import annotations

import contextlib
import gc
import json
import logging
import resource
import tempfile
from pathlib import Path

import polars as pl
from packaging.version import Version
from pydantic_core import from_json
from datasets import load_dataset
from mteb.benchmarks._create_table import _training_datasets_cached
from mteb.cache import LoadExperimentEnum, ResultCache
from mteb.get_tasks import _TASKS_REGISTRY
from mteb.models.model_implementations import MODEL_REGISTRY
from mteb.results import BenchmarkResults, TaskResult
from mteb.results.task_result import _parse_mteb_version_min
from mteb.results.benchmark_results import (
    _has_meaningful_value,
    _serialize_experiment_kwargs_to_name,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

DEFAULT_REPO_ID = "mteb/results"

_CAT = pl.Categorical
SCHEMA = {
    "model_name": _CAT,
    "model_revision": _CAT,
    "task_name": _CAT,
    "split": _CAT,
    "language": pl.List(pl.String),
    "subset": _CAT,
    "score": pl.Float64,
    # free-form experiment kwargs, kept as an opaque JSON string
    "experiments": _CAT,
    "_experiment_id": _CAT,
    "is_public": pl.Boolean,
    "trained_on": pl.Boolean,
}


_MIN_CURRENT_FORMAT = Version("1.11.0")


@contextlib.contextmanager
def fast_main_score_loading():
    """Make ``load_results(only_main_score=True)`` much cheaper.

    ``TaskResult.from_disk`` parses every file twice, validates all scores (including a
    ``json.dumps`` per subset) and ``only_main_score()`` then throws almost all of it away
    again. Here a file is parsed once and only ``hf_subset``/``main_score``/``languages``
    are kept. Anything unusual (old formats, missing keys, validation errors) falls back to
    the original implementation, so the result is the same as before.
    """
    original_from_disk = TaskResult.from_disk
    original_only_main_score = TaskResult.only_main_score

    def from_disk(path: Path, load_historic_data: bool = True) -> TaskResult:
        try:
            # pydantic's rust parser: ~1.7x faster than `json` and parses NaN/Infinity the same
            data = from_json(Path(path).read_bytes())
            min_version = _parse_mteb_version_min(data.get("mteb_version"))
            if min_version is None or min_version < _MIN_CURRENT_FORMAT:
                raise ValueError("not the current format")
            data["scores"] = {
                split: [
                    {
                        "hf_subset": item["hf_subset"],
                        "main_score": item["main_score"],
                        "languages": item["languages"],
                    }
                    for item in items
                ]
                for split, items in data["scores"].items()
            }
            # same as what `only_main_score()` does: no re-validation of data that was just
            # parsed from JSON
            return TaskResult.from_validated(
                **{k: v for k, v in data.items() if k in TaskResult.model_fields}
            )
        except Exception:
            return original_only_main_score(original_from_disk(path, load_historic_data))

    TaskResult.from_disk = staticmethod(from_disk)
    # results are already reduced to the main score when loaded
    TaskResult.only_main_score = lambda self: self
    try:
        yield
    finally:
        TaskResult.from_disk = original_from_disk
        TaskResult.only_main_score = original_only_main_score


def _peak_rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _experiment_kwargs(model_result) -> dict | None:
    """Experiment kwargs of a model (same logic as ``BenchmarkResults._build_pre_agg_df``)."""
    meta = model_result.model_meta
    if meta is None or not meta.experiment_kwargs:
        return None
    # Historical model_meta.json may predate the meaningful-value filter
    exp_kwargs = {
        k: v for k, v in meta.experiment_kwargs.items() if _has_meaningful_value(v)
    } or None
    if not exp_kwargs:
        return None
    default_meta = MODEL_REGISTRY.get(model_result.model_name)
    for field, value in (
        ("model_type", meta.model_type),
        ("embed_dim", meta.embed_dim),
        ("output_dtypes", meta.output_dtypes),
    ):
        default_value = getattr(default_meta, field) if default_meta is not None else None
        if value != default_value and _has_meaningful_value(value):
            exp_kwargs[field] = value
    return exp_kwargs


def build_leaderboard_frame(all_results: BenchmarkResults) -> pl.DataFrame:
    """One row per model/task/split/subset. Consumes (empties) ``all_results``."""
    model_results = all_results.model_results
    model_results.reverse()  # pop() below releases models in the original order
    is_public: dict[str, bool] = {}
    frames = []
    while model_results:
        model_result = model_results.pop()
        model_name = model_result.model_name
        exp_kwargs = _experiment_kwargs(model_result)
        experiments = (
            json.dumps(exp_kwargs, sort_keys=True, default=str) if exp_kwargs else None
        )
        experiment_id = (
            model_result.experiment_name
            or _serialize_experiment_kwargs_to_name(exp_kwargs)
            or ""
        )
        trained_on_tasks = _training_datasets_cached(model_name) or frozenset()

        cols: dict[str, list] = {
            k: [] for k in ("task_name", "split", "language", "subset", "score")
        }
        public: list[bool] = []
        trained: list[bool] = []
        for task_result in model_result.task_results:
            task_name = task_result.task_name
            if task_name not in is_public:
                task = _TASKS_REGISTRY.get(task_name)
                is_public[task_name] = task.metadata.is_public if task else True
            for split, scores_list in task_result.scores.items():
                for item in scores_list:
                    cols["task_name"].append(task_name)
                    cols["split"].append(split)
                    cols["language"].append(item.get("languages", ["Unknown"]))
                    cols["subset"].append(item.get("hf_subset", "default"))
                    cols["score"].append(item.get("main_score", None))
                    public.append(is_public[task_name])
                    trained.append(task_name in trained_on_tasks)
        n = len(public)
        if n:
            frames.append(
                pl.DataFrame(
                    {
                        "model_name": [model_name] * n,
                        "model_revision": [model_result.model_revision] * n,
                        **cols,
                        "experiments": [experiments] * n,
                        "_experiment_id": [experiment_id] * n,
                        "is_public": public,
                        "trained_on": trained,
                    },
                    schema=SCHEMA,
                )
            )
        del model_result
    if not frames:
        raise RuntimeError("No results found to push")
    return pl.concat(frames)


def main():
    results_dir = Path(Path(__file__).resolve().parent.parent).resolve()
    if not results_dir.is_dir():
        raise RuntimeError(f"Results dir not found: {results_dir}")

    cache = ResultCache(cache_path=results_dir)
    logger.info("Loading all results from %s", cache.cache_path)
    with fast_main_score_loading():
        all_results = cache.load_results(
            require_model_meta=False,
            include_remote=False,
            only_main_score=True,
            load_experiments=LoadExperimentEnum.MATCH_NAME,
        )
    logger.info("Finished loading results (peak RSS %.0f MiB)", _peak_rss_mib())

    df = build_leaderboard_frame(all_results)
    del all_results
    gc.collect()
    logger.info("Built %d rows (peak RSS %.0f MiB)", len(df), _peak_rss_mib())

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "leaderboard.parquet"
        df.write_parquet(path)
        del df
        gc.collect()
        ds = load_dataset(
            "parquet", data_files=str(path), split="train", cache_dir=str(Path(tmp) / "cache")
        )
        logger.info(
            "Starting upload of %d rows to %s (peak RSS %.0f MiB)",
            len(ds),
            DEFAULT_REPO_ID,
            _peak_rss_mib(),
        )
        ds.push_to_hub(DEFAULT_REPO_ID)


if __name__ == "__main__":
    main()
