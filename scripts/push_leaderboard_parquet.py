#!/usr/bin/env python
"""Build the leaderboard dataset from all results and push it to the Hub.

Memory is the bottleneck here: converting everything in one go (pandas -> polars ->
datasets) holds several copies of ~8M rows in RAM on top of the loaded results and
used to get the runner OOM-killed. Instead the results are converted in small chunks,
each chunk is written to a parquet shard on disk and released, and the Hub dataset is
built memory-mapped from those shards.
"""
from __future__ import annotations

import gc
import logging
import resource
import tempfile
from pathlib import Path

import polars as pl
from datasets import load_dataset
from mteb.cache import LoadExperimentEnum, ResultCache
from mteb.results import BenchmarkResults

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

DEFAULT_REPO_ID = "mteb/results"
MODELS_PER_CHUNK = 25


def _peak_rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _write_shards(all_results: BenchmarkResults, out_dir: Path) -> int:
    """Convert results chunk by chunk to parquet shards, freeing models as we go."""
    model_results = all_results.model_results
    # Pop from the back so that the loaded results are released while converting.
    model_results.reverse()
    n_shards = 0
    while model_results:
        chunk = [
            model_results.pop() for _ in range(min(MODELS_PER_CHUNK, len(model_results)))
        ]
        # model_construct skips pydantic validation (which would copy the models)
        df = BenchmarkResults.model_construct(model_results=chunk)._build_pre_agg_df(
            include_model_revision=True
        )
        del chunk
        if df is not None and not df.empty:
            # string columns (not categoricals) so all shards share one schema
            pl_df = pl.from_pandas(df).with_columns(pl.col(pl.Categorical).cast(pl.String))
            pl_df.write_parquet(out_dir / f"shard-{n_shards:05d}.parquet")
            n_shards += 1
            del pl_df
        del df
        gc.collect()
        logger.info(
            "Wrote shard %d, %d models left (peak RSS %.0f MiB)",
            n_shards,
            len(model_results),
            _peak_rss_mib(),
        )
    return n_shards


def main():
    results_dir = Path(Path(__file__).resolve().parent.parent).resolve()
    if not results_dir.is_dir():
        raise RuntimeError(f"Results dir not found: {results_dir}")

    cache = ResultCache(cache_path=results_dir)
    logger.info("Loading all results from %s", cache.cache_path)
    all_results = cache.load_results(
        require_model_meta=False,
        include_remote=False,
        only_main_score=True,
        load_experiments=LoadExperimentEnum.MATCH_NAME,
    )
    logger.info("Finished loading results (peak RSS %.0f MiB)", _peak_rss_mib())

    with tempfile.TemporaryDirectory() as tmp:
        shard_dir = Path(tmp)
        n_shards = _write_shards(all_results, shard_dir)
        del all_results
        if n_shards == 0:
            raise RuntimeError("No results found to push")

        ds = load_dataset(
            "parquet",
            data_files=str(shard_dir / "*.parquet"),
            split="train",
            cache_dir=str(shard_dir / "cache"),
        )
        logger.info("Built %d rows. Starting upload to %s", len(ds), DEFAULT_REPO_ID)
        ds.push_to_hub(DEFAULT_REPO_ID)


if __name__ == "__main__":
    main()
