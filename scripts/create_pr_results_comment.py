"""
Script to generate a Markdown comparison table for new model results in a pull request.

Usage:
    gh pr checkout {pr-number}
    python scripts/create_pr_results_comment.py [--models MODEL1 MODEL2 ...] [--output OUTPUT_FILE]

Description:
    - Compares new model results (added in the current PR) against reference models.
    - Outputs a Markdown file with results for each new model and highlights the best scores.
    - Also generates a table comparing old (base branch) vs new (PR) scores for updated result files.
    - By default, compares against: intfloat/multilingual-e5-large and google/gemini-embedding-001.
    - You can specify reference models with the --models argument.

Arguments:
    --reference-models: List of reference models to compare against (default: intfloat/multilingual-e5-large google/gemini-embedding-001)
    --output: Output markdown file for reference model comparison (default: model-comparison.md)

Example:
    python scripts/create_pr_results_comment.py --models intfloat/multilingual-e5-large myorg/my-new-model --output model-comparison.md
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
from collections import defaultdict
from pathlib import Path

import mteb
import pandas as pd
from mteb import AbsTask
from mteb.models import ModelMeta
from mteb.results import BenchmarkResults
from mteb.cache import ResultCache

ModelName = str

# Default reference models to compare against
REFERENCE_MODELS: list[str] = [
    "intfloat/multilingual-e5-large",
    "google/gemini-embedding-001",
]

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

repo_path = Path(__file__).parents[1]

cache = ResultCache(repo_path)

def get_diff_from_main() -> list[str]:
    differences = subprocess.run(
        ["git", "diff", "--name-only", "origin/main...HEAD"],
        cwd=repo_path,
        text=True,
        capture_output=True,
    ).stdout.splitlines()

    return differences


def extract_new_models_and_tasks(
    differences: list[str],
) -> dict[ModelMeta, list[AbsTask]]:
    diffs = [repo_path / diff for diff in differences]
    result_diffs = filter(
        lambda p: p.exists() and p.suffix == ".json" and p.name != "model_meta.json",
        diffs,
    )

    models_tasks = defaultdict(list)
    for diff in result_diffs:
        model_meta = diff.parent / "model_meta.json"
        task_name = diff.stem

        with model_meta.open("r") as f:
            model_meta = ModelMeta.model_validate_json_resolved(f.read())

        with diff.open("r") as f:
            task_result = json.load(f)

        splits = set()
        subsets = set()
        for split_name, split_results in task_result.get("scores", {}).items():
            splits.add(split_name)
            for subset_result in split_results:
                subsets.add(subset_result["hf_subset"])

        task = mteb.get_task(
            task_name, eval_splits=list(splits), hf_subsets=list(subsets)
        )
        models_tasks[model_meta].append(task)

    return models_tasks


def _label_experiments(results: BenchmarkResults) -> BenchmarkResults:
    """Give experiments distinct names before MTEB groups scores by model and revision."""
    return BenchmarkResults(
        model_results=[
            result.model_copy(update={"model_name": result.model_meta.model_name_with_experiment})
            if result.model_meta and result.model_meta.experiment_kwargs
            else result
            for result in results
        ]
    )


def create_comparison_table(
    model_meta: ModelMeta,
    tasks: list[AbsTask],
    reference_models: list[ModelName],
    models_in_pr: list[ModelName],
) -> tuple[pd.DataFrame, list[str], set[str] | None]:
    model = model_meta.name
    new_model_revision = model_meta.revision
    max_col_name = "Max result"
    max_model_col_name = "Model with max result"
    task_col_name = "task_name"
    in_training_col_name = "In Training Data"

    # Preserve the changed revision and experiment kwargs. String queries
    # otherwise exclude experiments under ResultCache's MATCH_KWARGS default.
    submitted = cache.load_results(
        models=[model_meta] if model_meta.experiment_kwargs else [model],
        tasks=tasks, validate_and_filter=True,
    )
    if model_meta.experiment_kwargs and model in reference_models:
        submitted = _label_experiments(submitted)
        model = model_meta.model_name_with_experiment
    references = (
        cache.load_results(models=reference_models, tasks=tasks, validate_and_filter=True)
        if reference_models else BenchmarkResults(model_results=[])
    )
    results = BenchmarkResults(model_results=[*submitted.model_results, *references.model_results])
    df = results.to_dataframe(include_model_revision=True)
    if "is_public" in df.columns:
        df.drop(columns=["is_public"], level=0, inplace=True)
    if isinstance(df.columns, pd.MultiIndex) and "experiment_id" in df.columns.names:
        # The submitted variant was selected above; keep the report's existing
        # model/revision columns across both MTEB dataframe APIs.
        columns = df.columns.droplevel("experiment_id")
        if not columns.is_unique:
            raise ValueError("Multiple experiment variants remain in one comparison table")
        df.columns = columns
    new_df_columns = []
    columns_to_merge = defaultdict(list)
    new_model_revisions = []
    for model_name, revision in df.columns:
        col_with_revision = f"{model_name}__{revision}"
        new_df_columns.append(col_with_revision)
        if model_name != model:
            columns_to_merge[model_name].append(col_with_revision)
        else:
            new_model_revisions.append(col_with_revision)
    # if only one revision of the new model exists, then no need to show revision in the column name
    if len(new_model_revisions) == 1:
        columns_to_merge[model] = new_model_revisions

    df.columns = new_df_columns

    # Merge columns with the same model name by taking the maximum value
    for model_name, cols in columns_to_merge.items():
        if len(cols) > 1:
            df[model_name] = df[cols].max(axis=1)
            df.drop(columns=cols, inplace=True)
        else:
            df.rename(columns={cols[0]: model_name}, inplace=True)

    if df.empty:
        raise ValueError(f"No results found for models {[model, *reference_models]} on tasks {tasks}")

    df[max_col_name] = None
    df[max_model_col_name] = ''
    df[in_training_col_name] = False
    task_results = cache.load_results(
        tasks=tasks, validate_and_filter=True, load_experiments="match_name"
    )
    # Join revisions before labeling so MTEB can still look up the canonical revision.
    competitors = _label_experiments(task_results.join_revisions())
    task_results_df = competitors.to_dataframe(format="long", include_model_revision=True)
    if task_results_df.empty:
        task_results_df = pd.DataFrame(columns=["task_name", "score", "model_name"])
    else:
        task_results_df = task_results_df[~task_results_df["model_name"].isin(models_in_pr)].copy()
        # Some scores are percentages.
        task_results_df.loc[task_results_df["score"] > 1, "score"] /= 100

    all_training_datasets = model_meta.get_training_datasets()

    if all_training_datasets:
        df.loc[
            df[task_col_name].isin(all_training_datasets),
            in_training_col_name
        ] = True

    max_dataframe = task_results_df.sort_values(
        "score", ascending=False
    ).drop_duplicates(subset=task_col_name, keep="first")
    high_model_performance_tasks = []

    model_select_column = (
        model if model in df.columns else f"{model}__{new_model_revision}"
    )
    if not max_dataframe.empty:
        for _, row in max_dataframe.iterrows():
            task_name = row["task_name"]
            df.loc[df[task_col_name] == task_name, max_col_name] = row["score"]
            df.loc[df[task_col_name] == task_name, max_model_col_name] = row[
                "model_name"
            ]
            model_score = df.loc[
                df[task_col_name] == task_name, model_select_column
            ].values[0]
            if model_score > row["score"]:
                high_model_performance_tasks.append(task_name)

    averages: dict[str, float | None] = {}
    for col in df.columns:
        if col in (task_col_name, in_training_col_name, max_model_col_name):
            continue
        avg = pd.to_numeric(df[col], errors="coerce").mean()
        averages[col] = avg if pd.notna(avg) else None

    avg_row = pd.DataFrame(
        {
            task_col_name: ["**Average**"],
            in_training_col_name: ["-"],
            max_model_col_name: ["-"],
            **{col: [val] for col, val in averages.items()},
        }
    )
    return pd.concat([df, avg_row], ignore_index=True), high_model_performance_tasks, all_training_datasets


def highlight_max_bold(
    df: pd.DataFrame, exclude_cols: list[str] = ["task_name", "In Training Data"]
) -> pd.DataFrame:
    result_df = df.copy()

    def format_score(x):
        if isinstance(x, (int, float)) and pd.notna(x):
            s = f"{x:.3f}"
            if s.startswith("0."):
                return s[1:]
            elif s.startswith("-0."):
                return "-" + s[2:]
            return s
        return x

    for col in result_df.columns:
        if col not in exclude_cols and col != "In Training Data":
            result_df[col] = result_df[col].apply(format_score)

    tmp = df.drop(columns=exclude_cols)
    for idx in df.index:
        row = pd.to_numeric(tmp.loc[idx], errors="coerce")
        if row.isna().all():
            continue
        max_col = row.idxmax()
        if pd.notna(row[max_col]):
            result_df.at[idx, max_col] = f"**{result_df.at[idx, max_col]}**"

    # add revisions row if at least one column has revision
    revisions = []
    new_df_columns = []
    at_least_one_revision = False
    for col in result_df.columns:
        if "__" in col and not col.endswith(")"):
            at_least_one_revision = True
            model_name, revision = col.rsplit("__", 1)
            revisions.append(revision)
            new_df_columns.append(model_name)
        elif col == "task_name":
            revisions.append("**Revisions**")
            new_df_columns.append(col)
        else:
            revisions.append("")
            new_df_columns.append(col)

    if at_least_one_revision:
        # add row with revisions after the header
        revisions_row = pd.DataFrame(
            {col: [rev] for col, rev in zip(result_df.columns, revisions)}
        )
        result_df = pd.concat(
            [revisions_row, result_df], ignore_index=True
        ).reset_index(drop=True)
        result_df.columns = new_df_columns

    return result_df


def generate_markdown_content(
    model_tasks: dict[ModelMeta, list[AbsTask]], reference_models: list[str]
) -> str:
    if not model_tasks:
        return "# Model Results Comparison\n\nNo new model results found in this PR."

    new_models = list(dict.fromkeys(meta.name for meta in model_tasks))
    submitted_runs = [meta.model_name_with_experiment for meta in model_tasks]

    parts: list[str] = [
        "# Model Results Comparison",
        "",
        f"**Reference models:** {', '.join(f'`{m}`' for m in reference_models)}",
        f"**New models evaluated:** {', '.join(f'`{m}`' for m in new_models)}",
        "",
    ]

    for model_meta, tasks in model_tasks.items():
        parts.append(f"## Results for `{model_meta.model_name_with_experiment}`")
        if model_meta.experiment_kwargs:
            parts.extend([
                "",
                "```json",
                json.dumps(model_meta.experiment_kwargs, indent=2, ensure_ascii=False),
                "```",
                "",
            ])

        df, high_model_performance_tasks, _ = create_comparison_table(
            model_meta, tasks, reference_models, submitted_runs
        )
        bold_df = highlight_max_bold(df)
        parts.append(bold_df.to_markdown(index=False, disable_numparse=True))

        if len(high_model_performance_tasks) > 0:
            parts.extend(
                [
                    "",
                    "The submitted model beats the previous maximum on these tasks: "
                    + ", ".join(f"`{task}`" for task in high_model_performance_tasks),
                    "",
                ]
            )

        parts.extend(["", "---", ""])

    return "\n".join(parts)


def create_argparse() -> argparse.ArgumentParser:
    """Create the argument parser for the script."""
    parser = argparse.ArgumentParser(
        description="Create PR comment with results comparison."
    )
    parser.add_argument(
        "--reference-models",
        nargs="+",
        default=REFERENCE_MODELS,
        help="List of reference models to compare against (default: %(default)s)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("model-comparison.md"),
        help="Output markdown file for reference model comparison (default: model-comparison.md)",
    )
    return parser


def main(reference_models: list[str], output_path: Path) -> None:
    logger.info("Starting to create PR results comment...")
    logger.info(f"Using reference models: {', '.join(reference_models)}")
    diff = get_diff_from_main()
    
    model_tasks = extract_new_models_and_tasks(diff)
    markdown = generate_markdown_content(model_tasks, reference_models)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(markdown)


if __name__ == "__main__":
    parser = create_argparse()
    args = parser.parse_args()
    main(args.reference_models, args.output)
