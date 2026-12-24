# Dataset Reliability & Model Benchmark Report

- Overall Quality Gate: **PASS**
- Training dataset: `SYN-LOCAL-INTENT-TRAIN-004` (650 examples, 13 intents)
- Holdout dataset: `SYN-LOCAL-INTENT-HOLDOUT-001` (65 examples)

## 1. Automated Quality Gates

| Check | Status | Actual | Expected |
| --- | :---: | --- | --- |
| Zero exact duplicates in training set | **PASS** | `0` | `0` |
| Zero exact duplicates in holdout set | **PASS** | `0` | `0` |
| Zero exact overlap between train and holdout | **PASS** | `0` | `0` |
| Zero near-duplicates between holdout and train (cosine >= 0.85) | **PASS** | `0` | `0` |
| Balanced class distribution in training set | **PASS** | `min=50, max=50` | `min == max` |
| Balanced Vietnamese / English coverage (40%-60% each) | **PASS** | `VI 47.7% / EN 52.3%` | `40.0%-60.0%` |
| Stable 5-fold CV accuracy variance (std <= 5.0%) | **PASS** | `78.2% +/- 1.7%` | `std <= 5.0%` |

## 2. Dataset Statistics & Internal Consistency

| Metric | Value |
| --- | --- |
| Samples per intent (min / max) | 50 / 50 |
| Language split (VI / EN) | 310 (47.7%) / 340 (52.3%) |
| Comment length in words (min / median / max) | 2 / 9 / 15 |
| Unique vocabulary tokens | 1600 |
| Holdout-to-train max cosine similarity (mean / max) | 0.454 / 0.722 |
| Inter-class centroid cosine similarity (avg / max) | 0.374 / 0.642 (`price_question` vs `product_information`) |
| 5-Fold Stratified CV Accuracy | 78.1% +/- 1.7% |
| 5-Fold Stratified CV Macro F1 | 77.6% +/- 1.9% |
| 5-Fold Stratified CV Macro Precision | 79.2% +/- 2.0% |

## 3. Multi-Model Comparison (Same 650-Train / 65-Holdout Split)

| Model | Raw Acc | Raw Macro F1 | Selective Acc | Unknown FA (Sel.) | Latency (ms/cmt) |
| --- | ---: | ---: | ---: | ---: | ---: |
| **TF-IDF (char_wb 2-5) + LogisticRegression [SYSTEM]** | 92.3% | 92.2% | 100.0% | 0.0% | 0.83 |
| TF-IDF (char_wb 2-5) + SGDClassifier (log_loss) | 92.3% | 91.8% | 91.7% | 60.0% | 0.89 |
| TF-IDF (char_wb 2-5) + LinearSVC | 90.8% | 91.0% | N/A | N/A | 0.36 |
| TF-IDF (char_wb 2-5) + ComplementNB | 83.1% | 83.1% | 87.7% | 20.0% | 0.80 |
| TF-IDF (char_wb 2-5) + MultinomialNB | 81.5% | 79.9% | 88.1% | 40.0% | 0.81 |
| TF-IDF (word 1-2) + LogisticRegression | 80.0% | 77.6% | 91.8% | 20.0% | 0.39 |
| TF-IDF (char_wb 2-5) + RandomForest (200 trees) | 73.8% | 73.6% | 89.4% | 0.0% | 28.55 |
