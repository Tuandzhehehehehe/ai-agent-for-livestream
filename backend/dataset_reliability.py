"""Dataset reliability audit and multi-model benchmark for local intent classification.

Run directly from the repository root:
    python -m backend.dataset_reliability
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression, SGDClassifier
from sklearn.metrics import accuracy_score, f1_score, precision_score, recall_score
from sklearn.metrics.pairwise import cosine_similarity
from sklearn.model_selection import StratifiedKFold, cross_validate
from sklearn.naive_bayes import ComplementNB, MultinomialNB
from sklearn.pipeline import Pipeline
from sklearn.svm import LinearSVC

from backend.local_model import (
    DEFAULT_CONFIDENCE_MARGIN,
    DEFAULT_CONFIDENCE_THRESHOLD,
    HOLDOUT_DATA_PATH,
    TRAINING_DATA_PATH,
)
from backend.order_parser import is_vietnamese_text

DEFAULT_JSON_REPORT_PATH = (
    Path(__file__).resolve().parents[1] / "reports" / "dataset_reliability_report.json"
)
DEFAULT_MARKDOWN_REPORT_PATH = (
    Path(__file__).resolve().parents[1] / "docs" / "DATASET_RELIABILITY_REPORT.md"
)
DEFAULT_NEAR_DUP_THRESHOLD = 0.85
DEFAULT_CV_FOLDS = 5


def load_intent_dataset(
    path: str | Path,
) -> tuple[list[str], list[str], dict[str, list[str]], dict[str, Any]]:
    """Load an intent dataset JSON file into flat (texts, labels), map, and metadata."""
    dataset_path = Path(path)
    data = json.loads(dataset_path.read_text(encoding="utf-8"))
    examples_by_intent = data.get("examples")
    if not isinstance(examples_by_intent, dict):
        raise ValueError(f"Dataset {dataset_path} must contain an 'examples' object")

    texts: list[str] = []
    labels: list[str] = []
    for intent, items in examples_by_intent.items():
        if not isinstance(items, list):
            raise ValueError(f"Intent {intent!r} examples must be a list")
        for text in items:
            texts.append(str(text))
            labels.append(str(intent))

    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    return texts, labels, examples_by_intent, metadata


def _find_exact_duplicates(texts: list[str]) -> list[str]:
    seen: set[str] = set()
    dups: list[str] = []
    for text in texts:
        norm = text.strip().casefold()
        if norm in seen:
            dups.append(text)
        else:
            seen.add(norm)
    return dups


def audit_dataset_reliability(
    *,
    training_data_path: str | Path = TRAINING_DATA_PATH,
    holdout_data_path: str | Path = HOLDOUT_DATA_PATH,
    near_dup_threshold: float = DEFAULT_NEAR_DUP_THRESHOLD,
    cv_folds: int = DEFAULT_CV_FOLDS,
) -> dict[str, Any]:
    """Run integrity, leakage, balance, diversity, and cross-validation checks."""
    X_train, y_train, train_map, train_meta = load_intent_dataset(training_data_path)
    X_holdout, y_holdout, holdout_map, holdout_meta = load_intent_dataset(holdout_data_path)

    # 1. Exact duplicate and leakage checks
    train_dups = _find_exact_duplicates(X_train)
    holdout_dups = _find_exact_duplicates(X_holdout)
    train_norm_set = {t.strip().casefold() for t in X_train}
    holdout_norm_set = {t.strip().casefold() for t in X_holdout}
    exact_overlap = sorted(train_norm_set & holdout_norm_set)

    # 2. Near-duplicate check between holdout and training sets (char_wb TF-IDF cosine)
    char_vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True)
    M_train = char_vec.fit_transform(X_train)
    M_holdout = char_vec.transform(X_holdout)
    sim_matrix = cosine_similarity(M_holdout, M_train)
    max_sims = sim_matrix.max(axis=1)
    near_dup_count = int((max_sims >= near_dup_threshold).sum())

    # 3. Class balance, language coverage, length & vocabulary stats
    per_class_train = {intent: len(items) for intent, items in sorted(train_map.items())}
    per_class_holdout = {intent: len(items) for intent, items in sorted(holdout_map.items())}
    train_counts = list(per_class_train.values())
    word_lens = [len(t.split()) for t in X_train]
    vi_count = sum(1 for t in X_train if is_vietnamese_text(t))
    en_count = len(X_train) - vi_count
    vi_pct = round(vi_count / len(X_train) * 100.0, 1) if X_train else 0.0
    en_pct = round(en_count / len(X_train) * 100.0, 1) if X_train else 0.0
    unique_words = len({w.lower() for t in X_train for w in t.split()})

    # 4. Stratified K-Fold Cross-Validation on training set (label consistency)
    cv_pipeline = Pipeline(
        steps=[
            (
                "tfidf",
                TfidfVectorizer(
                    analyzer="char_wb",
                    ngram_range=(2, 5),
                    sublinear_tf=True,
                    max_features=30_000,
                ),
            ),
            (
                "clf",
                LogisticRegression(
                    class_weight="balanced",
                    max_iter=1000,
                    random_state=0,
                ),
            ),
        ]
    )
    skf = StratifiedKFold(n_splits=cv_folds, shuffle=True, random_state=42)
    cv_scores = cross_validate(
        cv_pipeline,
        X_train,
        y_train,
        cv=skf,
        scoring=["accuracy", "f1_macro", "precision_macro"],
    )
    cv_acc_mean = float(cv_scores["test_accuracy"].mean())
    cv_acc_std = float(cv_scores["test_accuracy"].std())
    cv_f1_mean = float(cv_scores["test_f1_macro"].mean())
    cv_f1_std = float(cv_scores["test_f1_macro"].std())
    cv_prec_mean = float(cv_scores["test_precision_macro"].mean())
    cv_prec_std = float(cv_scores["test_precision_macro"].std())

    # 5. Inter-class centroid cosine similarity (semantic separability)
    intents_sorted = sorted(train_map.keys())
    centroids = []
    for intent in intents_sorted:
        idx = [i for i, label in enumerate(y_train) if label == intent]
        centroids.append(np.asarray(M_train[idx].mean(axis=0)).ravel())
    centroid_sim = cosine_similarity(np.vstack(centroids))
    np.fill_diagonal(centroid_sim, 0.0)
    avg_inter_class_sim = float(centroid_sim.mean())
    max_flat_idx = int(np.argmax(centroid_sim))
    max_r, max_c = divmod(max_flat_idx, len(intents_sorted))
    max_inter_class_sim = float(centroid_sim[max_r, max_c])
    closest_pair = [intents_sorted[max_r], intents_sorted[max_c]]

    # 6. Automated PASS/FAIL quality gates
    checks = [
        {
            "id": "zero_exact_dups_in_train",
            "label": "Zero exact duplicates in training set",
            "passed": len(train_dups) == 0,
            "actual": len(train_dups),
            "expected": "0",
        },
        {
            "id": "zero_exact_dups_in_holdout",
            "label": "Zero exact duplicates in holdout set",
            "passed": len(holdout_dups) == 0,
            "actual": len(holdout_dups),
            "expected": "0",
        },
        {
            "id": "zero_train_holdout_leakage",
            "label": "Zero exact overlap between train and holdout",
            "passed": len(exact_overlap) == 0,
            "actual": len(exact_overlap),
            "expected": "0",
        },
        {
            "id": "zero_near_dup_leakage",
            "label": f"Zero near-duplicates between holdout and train (cosine >= {near_dup_threshold:.2f})",
            "passed": near_dup_count == 0,
            "actual": near_dup_count,
            "expected": "0",
        },
        {
            "id": "perfect_class_balance",
            "label": "Balanced class distribution in training set",
            "passed": min(train_counts) == max(train_counts),
            "actual": f"min={min(train_counts)}, max={max(train_counts)}",
            "expected": "min == max",
        },
        {
            "id": "balanced_bilingual_coverage",
            "label": "Balanced Vietnamese / English coverage (40%-60% each)",
            "passed": 40.0 <= vi_pct <= 60.0,
            "actual": f"VI {vi_pct:.1f}% / EN {en_pct:.1f}%",
            "expected": "40.0%-60.0%",
        },
        {
            "id": "low_cv_variance",
            "label": f"Stable {cv_folds}-fold CV accuracy variance (std <= 5.0%)",
            "passed": cv_acc_std <= 0.05,
            "actual": f"{cv_acc_mean * 100:.1f}% +/- {cv_acc_std * 100:.1f}%",
            "expected": "std <= 5.0%",
        },
    ]

    return {
        "training_dataset_id": train_meta.get("dataset_id", Path(training_data_path).name),
        "holdout_dataset_id": holdout_meta.get("dataset_id", Path(holdout_data_path).name),
        "overall_passed": all(c["passed"] for c in checks),
        "checks": checks,
        "summary": {
            "train_total": len(X_train),
            "holdout_total": len(X_holdout),
            "num_classes": len(train_map),
            "min_per_class": min(train_counts),
            "max_per_class": max(train_counts),
            "exact_dups_in_train": len(train_dups),
            "exact_dups_in_holdout": len(holdout_dups),
            "exact_train_holdout_overlap": len(exact_overlap),
            "near_dup_threshold": near_dup_threshold,
            "holdout_to_train_max_cosine_mean": round(float(max_sims.mean()), 3),
            "holdout_to_train_max_cosine_max": round(float(max_sims.max()), 3),
            "holdout_to_train_near_dups": near_dup_count,
            "vi_samples": vi_count,
            "vi_pct": vi_pct,
            "en_samples": en_count,
            "en_pct": en_pct,
            "word_len_min": min(word_lens),
            "word_len_median": int(np.median(word_lens)),
            "word_len_max": max(word_lens),
            "unique_words": unique_words,
            "avg_inter_class_centroid_cosine": round(avg_inter_class_sim, 3),
            "max_inter_class_centroid_cosine": round(max_inter_class_sim, 3),
            "closest_intent_pair": closest_pair,
        },
        "cross_validation": {
            "folds": cv_folds,
            "accuracy_mean": round(cv_acc_mean, 4),
            "accuracy_std": round(cv_acc_std, 4),
            "f1_macro_mean": round(cv_f1_mean, 4),
            "f1_macro_std": round(cv_f1_std, 4),
            "precision_macro_mean": round(cv_prec_mean, 4),
            "precision_macro_std": round(cv_prec_std, 4),
            "per_fold_accuracy": [round(float(v), 4) for v in cv_scores["test_accuracy"]],
        },
        "per_class_counts": {
            "train": per_class_train,
            "holdout": per_class_holdout,
        },
    }


def _make_char_tfidf() -> TfidfVectorizer:
    return TfidfVectorizer(
        analyzer="char_wb",
        ngram_range=(2, 5),
        sublinear_tf=True,
        max_features=30_000,
    )


def _make_word_tfidf() -> TfidfVectorizer:
    return TfidfVectorizer(
        analyzer="word",
        ngram_range=(1, 2),
        sublinear_tf=True,
        max_features=30_000,
    )


def benchmark_intent_models(
    *,
    training_data_path: str | Path = TRAINING_DATA_PATH,
    holdout_data_path: str | Path = HOLDOUT_DATA_PATH,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    confidence_margin: float = DEFAULT_CONFIDENCE_MARGIN,
) -> list[dict[str, Any]]:
    """Compare 7 scikit-learn text classifiers on the same train/holdout split."""
    X_train, y_train, _, _ = load_intent_dataset(training_data_path)
    X_test, y_test, _, _ = load_intent_dataset(holdout_data_path)

    models: list[tuple[str, bool, Pipeline]] = [
        (
            "TF-IDF (char_wb 2-5) + LogisticRegression",
            True,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    (
                        "clf",
                        LogisticRegression(
                            class_weight="balanced", max_iter=1000, random_state=0
                        ),
                    ),
                ]
            ),
        ),
        (
            "TF-IDF (word 1-2) + LogisticRegression",
            False,
            Pipeline(
                [
                    ("tfidf", _make_word_tfidf()),
                    (
                        "clf",
                        LogisticRegression(
                            class_weight="balanced", max_iter=1000, random_state=0
                        ),
                    ),
                ]
            ),
        ),
        (
            "TF-IDF (char_wb 2-5) + LinearSVC",
            False,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    ("clf", LinearSVC(class_weight="balanced", random_state=0)),
                ]
            ),
        ),
        (
            "TF-IDF (char_wb 2-5) + MultinomialNB",
            False,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    ("clf", MultinomialNB(alpha=0.5)),
                ]
            ),
        ),
        (
            "TF-IDF (char_wb 2-5) + ComplementNB",
            False,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    ("clf", ComplementNB(alpha=0.5)),
                ]
            ),
        ),
        (
            "TF-IDF (char_wb 2-5) + SGDClassifier (log_loss)",
            False,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    (
                        "clf",
                        SGDClassifier(
                            loss="log_loss",
                            class_weight="balanced",
                            max_iter=1000,
                            random_state=0,
                        ),
                    ),
                ]
            ),
        ),
        (
            "TF-IDF (char_wb 2-5) + RandomForest (200 trees)",
            False,
            Pipeline(
                [
                    ("tfidf", _make_char_tfidf()),
                    (
                        "clf",
                        RandomForestClassifier(
                            n_estimators=200,
                            class_weight="balanced",
                            random_state=0,
                            n_jobs=-1,
                        ),
                    ),
                ]
            ),
        ),
    ]

    unk_indices = [i for i, label in enumerate(y_test) if label == "unknown"]
    results: list[dict[str, Any]] = []
    for name, is_system, pipe in models:
        t0 = time.perf_counter()
        pipe.fit(X_train, y_train)
        train_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        raw_preds = [str(pipe.predict([text])[0]) for text in X_test]
        infer_ms = ((time.perf_counter() - t1) * 1000.0) / max(len(X_test), 1)

        acc_raw = accuracy_score(y_test, raw_preds)
        prec_raw = precision_score(y_test, raw_preds, average="macro", zero_division=0)
        rec_raw = recall_score(y_test, raw_preds, average="macro", zero_division=0)
        f1_raw = f1_score(y_test, raw_preds, average="macro", zero_division=0)
        unk_fa_raw = (
            sum(1 for i in unk_indices if raw_preds[i] != "unknown") / len(unk_indices)
            if unk_indices
            else 0.0
        )

        sel_f1: float | None = None
        sel_acc: float | None = None
        unk_fa_sel: float | None = None
        if hasattr(pipe, "predict_proba"):
            probs = pipe.predict_proba(X_test)
            classes = pipe.named_steps["clf"].classes_
            sel_preds: list[str] = []
            for row in probs:
                best_i = int(np.argmax(row))
                second_i = int(np.argsort(row)[-2])
                conf = float(row[best_i])
                margin = conf - float(row[second_i])
                if conf < confidence_threshold or margin < confidence_margin:
                    sel_preds.append("unknown")
                else:
                    sel_preds.append(str(classes[best_i]))
            sel_f1 = float(f1_score(y_test, sel_preds, average="macro", zero_division=0))
            accepted = [i for i, pred in enumerate(sel_preds) if pred != "unknown"]
            sel_acc = (
                sum(1 for i in accepted if sel_preds[i] == y_test[i]) / len(accepted)
                if accepted
                else 0.0
            )
            unk_fa_sel = (
                sum(1 for i in unk_indices if sel_preds[i] != "unknown") / len(unk_indices)
                if unk_indices
                else 0.0
            )

        results.append(
            {
                "model": name,
                "is_system_model": is_system,
                "accuracy_raw": round(acc_raw * 100.0, 1),
                "macro_precision_raw": round(prec_raw * 100.0, 1),
                "macro_recall_raw": round(rec_raw * 100.0, 1),
                "macro_f1_raw": round(f1_raw * 100.0, 1),
                "unknown_false_accept_raw": round(unk_fa_raw * 100.0, 1),
                "selective_macro_f1": round(sel_f1 * 100.0, 1) if sel_f1 is not None else None,
                "selective_accuracy": round(sel_acc * 100.0, 1) if sel_acc is not None else None,
                "unknown_false_accept_selective": (
                    round(unk_fa_sel * 100.0, 1) if unk_fa_sel is not None else None
                ),
                "train_ms": round(train_ms, 1),
                "infer_ms_per_comment": round(infer_ms, 2),
            }
        )

    results.sort(key=lambda item: (item["macro_f1_raw"], item["accuracy_raw"]), reverse=True)
    return results


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render the audit and benchmark report as a Markdown document."""
    audit = report["audit"]
    summary = audit["summary"]
    cv = audit["cross_validation"]
    status_text = "PASS" if audit["overall_passed"] else "FAIL"

    lines = [
        "# Dataset Reliability & Model Benchmark Report",
        "",
        f"- Overall Quality Gate: **{status_text}**",
        f"- Training dataset: `{audit['training_dataset_id']}` ({summary['train_total']} examples, {summary['num_classes']} intents)",
        f"- Holdout dataset: `{audit['holdout_dataset_id']}` ({summary['holdout_total']} examples)",
        "",
        "## 1. Automated Quality Gates",
        "",
        "| Check | Status | Actual | Expected |",
        "| --- | :---: | --- | --- |",
    ]
    for check in audit["checks"]:
        badge = "PASS" if check["passed"] else "FAIL"
        lines.append(
            f"| {check['label']} | **{badge}** | `{check['actual']}` | `{check['expected']}` |"
        )

    lines.extend(
        [
            "",
            "## 2. Dataset Statistics & Internal Consistency",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Samples per intent (min / max) | {summary['min_per_class']} / {summary['max_per_class']} |",
            f"| Language split (VI / EN) | {summary['vi_samples']} ({summary['vi_pct']:.1f}%) / {summary['en_samples']} ({summary['en_pct']:.1f}%) |",
            f"| Comment length in words (min / median / max) | {summary['word_len_min']} / {summary['word_len_median']} / {summary['word_len_max']} |",
            f"| Unique vocabulary tokens | {summary['unique_words']} |",
            f"| Holdout-to-train max cosine similarity (mean / max) | {summary['holdout_to_train_max_cosine_mean']:.3f} / {summary['holdout_to_train_max_cosine_max']:.3f} |",
            f"| Inter-class centroid cosine similarity (avg / max) | {summary['avg_inter_class_centroid_cosine']:.3f} / {summary['max_inter_class_centroid_cosine']:.3f} (`{summary['closest_intent_pair'][0]}` vs `{summary['closest_intent_pair'][1]}`) |",
            f"| {cv['folds']}-Fold Stratified CV Accuracy | {cv['accuracy_mean'] * 100:.1f}% +/- {cv['accuracy_std'] * 100:.1f}% |",
            f"| {cv['folds']}-Fold Stratified CV Macro F1 | {cv['f1_macro_mean'] * 100:.1f}% +/- {cv['f1_macro_std'] * 100:.1f}% |",
            f"| {cv['folds']}-Fold Stratified CV Macro Precision | {cv['precision_macro_mean'] * 100:.1f}% +/- {cv['precision_macro_std'] * 100:.1f}% |",
        ]
    )

    benchmark = report.get("model_benchmark")
    if benchmark:
        lines.extend(
            [
                "",
                "## 3. Multi-Model Comparison (Same 650-Train / 65-Holdout Split)",
                "",
                "| Model | Raw Acc | Raw Macro F1 | Selective Acc | Unknown FA (Sel.) | Latency (ms/cmt) |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in benchmark:
            label = f"**{row['model']} [SYSTEM]**" if row["is_system_model"] else row["model"]
            sel_acc = f"{row['selective_accuracy']:.1f}%" if row["selective_accuracy"] is not None else "N/A"
            unk_fa = (
                f"{row['unknown_false_accept_selective']:.1f}%"
                if row["unknown_false_accept_selective"] is not None
                else "N/A"
            )
            lines.append(
                f"| {label} | {row['accuracy_raw']:.1f}% | {row['macro_f1_raw']:.1f}% "
                f"| {sel_acc} | {unk_fa} | {row['infer_ms_per_comment']:.2f} |"
            )

    lines.append("")
    return "\n".join(lines)


def write_reliability_report(
    report: dict[str, Any],
    *,
    json_path: str | Path = DEFAULT_JSON_REPORT_PATH,
    markdown_path: str | Path = DEFAULT_MARKDOWN_REPORT_PATH,
) -> None:
    """Persist the dataset reliability report in JSON and Markdown formats."""
    json_target = Path(json_path)
    markdown_target = Path(markdown_path)
    json_target.parent.mkdir(parents=True, exist_ok=True)
    markdown_target.parent.mkdir(parents=True, exist_ok=True)
    json_target.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown_target.write_text(render_markdown_report(report), encoding="utf-8")


def print_terminal_summary(report: dict[str, Any]) -> None:
    """Print a concise, readable terminal report."""
    audit = report["audit"]
    summary = audit["summary"]
    cv = audit["cross_validation"]
    overall = "PASS" if audit["overall_passed"] else "FAIL"

    print("=" * 78)
    print(f"DATASET RELIABILITY AUDIT [{overall}]")
    print("=" * 78)
    print(
        f"Train: {audit['training_dataset_id']} ({summary['train_total']} samples, "
        f"{summary['num_classes']} intents) | Holdout: {audit['holdout_dataset_id']} "
        f"({summary['holdout_total']} samples)"
    )
    print("-" * 78)
    for check in audit["checks"]:
        badge = "PASS" if check["passed"] else "FAIL"
        print(f"  [{badge}] {check['label']}: {check['actual']} (expected {check['expected']})")
    print("-" * 78)
    print(
        f"5-Fold CV : Acc {cv['accuracy_mean'] * 100:.1f}% +/- {cv['accuracy_std'] * 100:.1f}% | "
        f"Macro F1 {cv['f1_macro_mean'] * 100:.1f}% +/- {cv['f1_macro_std'] * 100:.1f}% | "
        f"Macro Prec {cv['precision_macro_mean'] * 100:.1f}% +/- {cv['precision_macro_std'] * 100:.1f}%"
    )
    print(
        f"Lexical   : words [min={summary['word_len_min']}, med={summary['word_len_median']}, "
        f"max={summary['word_len_max']}], unique={summary['unique_words']} | "
        f"Holdout->Train max cosine mean={summary['holdout_to_train_max_cosine_mean']:.3f}"
    )
    print(
        f"Centroids : avg inter-class cosine={summary['avg_inter_class_centroid_cosine']:.3f}, "
        f"max={summary['max_inter_class_centroid_cosine']:.3f} "
        f"({summary['closest_intent_pair'][0]} vs {summary['closest_intent_pair'][1]})"
    )

    benchmark = report.get("model_benchmark")
    if benchmark:
        print("=" * 78)
        print("MULTI-MODEL BENCHMARK (650 Train / 65 Holdout)")
        print("=" * 78)
        print(f"{'Model':<49} {'RawAcc':>6} {'RawF1':>6} {'SelAcc':>6} {'UnkFA':>6} {'ms':>6}")
        print("-" * 78)
        for row in benchmark:
            tag = " *" if row["is_system_model"] else ""
            name = (row["model"] + tag)[:49]
            sel_acc = f"{row['selective_accuracy']:.1f}%" if row["selective_accuracy"] is not None else "  N/A"
            unk_fa = (
                f"{row['unknown_false_accept_selective']:.1f}%"
                if row["unknown_false_accept_selective"] is not None
                else "  N/A"
            )
            print(
                f"{name:<49} {row['accuracy_raw']:>5.1f}% {row['macro_f1_raw']:>5.1f}% "
                f"{sel_acc:>6} {unk_fa:>6} {row['infer_ms_per_comment']:>6.2f}"
            )
        print("(* = model currently deployed in backend/local_model.py)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit intent dataset reliability and benchmark local text classifiers."
    )
    parser.add_argument(
        "--skip-benchmark",
        action="store_true",
        help="Run only dataset reliability checks without the 7-model benchmark.",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write JSON and Markdown report files.",
    )
    args = parser.parse_args(argv)

    audit = audit_dataset_reliability()
    report: dict[str, Any] = {"audit": audit}
    if not args.skip_benchmark:
        report["model_benchmark"] = benchmark_intent_models()

    if not args.no_write:
        write_reliability_report(report)

    print_terminal_summary(report)
    if not args.no_write:
        print("-" * 78)
        print(f"Wrote {DEFAULT_MARKDOWN_REPORT_PATH} and {DEFAULT_JSON_REPORT_PATH}.")

    return 0 if audit["overall_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
