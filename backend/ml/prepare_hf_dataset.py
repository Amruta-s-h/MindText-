"""
MindText - Hugging Face Dataset Inspection, Cleaning, Leakage Removal & CSV Export
Source: https://huggingface.co/datasets/bdstar/Tweets-Sentiment-Analysis

Prepares:
  - datasets/processed/train.csv       (from train/negative_sentences.json + train/positive_sentences.json; excludes train/DailyDialog.json non-tweet dialogues)
  - datasets/processed/validation.csv  (from validation/mteb.json)
  - datasets/processed/test.csv        (from test/ChatGPT_sentiment.json)

Each CSV contains columns: text, label (values: negative, neutral, positive).
Logs missing rows, class distributions, duplicates, conflicting labels, and cross-split overlaps.
"""

import csv
import json
import os
import sys
from collections import Counter, defaultdict

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(CURRENT_DIR)
PROJECT_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from services.text_cleaner import clean_text

RAW_DIR = os.path.join(PROJECT_DIR, "datasets", "raw")
PROCESSED_DIR = os.path.join(PROJECT_DIR, "datasets", "processed")
VALID_LABELS = {"negative", "neutral", "positive"}


def load_json_records(rel_path: str):
    fpath = os.path.join(RAW_DIR, rel_path)
    with open(fpath, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data


def clean_and_deduplicate(records, split_name: str):
    """
    Validates text & label, drops empty-after-cleaning rows, detects label conflicts,
    and deduplicates using cleaned-lowercased text while preserving original text.
    """
    stats = {
        "raw_total": len(records),
        "missing_or_invalid": 0,
        "empty_after_clean": 0,
        "conflicting_label_groups": 0,
        "conflicting_label_rows_removed": 0,
        "duplicate_rows_removed": 0,
        "kept": 0,
    }

    # First pass: group by normalized cleaned text to identify any label conflicts
    grouped_labels = defaultdict(set)
    valid_items = []

    for row in records:
        if not isinstance(row, dict):
            stats["missing_or_invalid"] += 1
            continue
        raw_text = row.get("text")
        raw_label = row.get("label")
        if not isinstance(raw_text, str) or not raw_text.strip():
            stats["missing_or_invalid"] += 1
            continue
        if not isinstance(raw_label, str) or raw_label.strip().lower() not in VALID_LABELS:
            stats["missing_or_invalid"] += 1
            continue

        norm_label = raw_label.strip().lower()
        cleaned = clean_text(raw_text)
        if not cleaned:
            stats["empty_after_clean"] += 1
            continue

        key = cleaned.lower()
        grouped_labels[key].add(norm_label)
        valid_items.append((raw_text.strip(), norm_label, key))

    conflicting_keys = {k for k, lbls in grouped_labels.items() if len(lbls) > 1}
    stats["conflicting_label_groups"] = len(conflicting_keys)

    seen_keys = set()
    kept_rows = []
    for raw_text, norm_label, key in valid_items:
        if key in conflicting_keys:
            stats["conflicting_label_rows_removed"] += 1
            continue
        if key in seen_keys:
            stats["duplicate_rows_removed"] += 1
            continue
        seen_keys.add(key)
        kept_rows.append((raw_text, norm_label, key))

    stats["kept"] = len(kept_rows)
    stats["class_distribution"] = dict(Counter(lbl for _, lbl, _ in kept_rows))
    print(f"[{split_name}] {stats}")
    return kept_rows, stats


def write_processed_csv(out_path: str, rows):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["text", "label"])
        for raw_text, norm_label, _ in rows:
            # Normalize embedded newlines/carriage returns so CSV rows stay 1-record-per-line
            safe_text = raw_text.replace("\r", " ").replace("\n", " ").strip()
            writer.writerow([safe_text, norm_label])


def main():
    print("Loading raw Hugging Face dataset files from:", RAW_DIR)
    neg_tweets = load_json_records("train/negative_sentences.json")
    pos_tweets = load_json_records("train/positive_sentences.json")
    daily_dialog = load_json_records("train/DailyDialog.json")
    val_mteb = load_json_records("validation/mteb.json")
    test_chatgpt = load_json_records("test/ChatGPT_sentiment.json")

    print("\n--- Excluded Non-Tweet File Inspection ---")
    print(
        f"train/DailyDialog.json: {len(daily_dialog)} rows excluded from tweet training "
        "(domain mismatch: scripted DailyDialog conversations, not tweets)."
    )

    print("\n--- Cleaning & Deduplicating Splits ---")
    test_rows, test_stats = clean_and_deduplicate(test_chatgpt, "test (ChatGPT_sentiment.json)")
    val_rows_raw, val_stats = clean_and_deduplicate(val_mteb, "validation (mteb.json)")
    train_rows_raw, train_stats = clean_and_deduplicate(
        neg_tweets + pos_tweets, "train (negative_sentences + positive_sentences)"
    )

    # Remove val-vs-test overlap from validation so test remains untouched
    test_keys = {k for _, _, k in test_rows}
    val_rows = [item for item in val_rows_raw if item[2] not in test_keys]
    val_test_overlap_removed = len(val_rows_raw) - len(val_rows)
    val_stats["overlap_with_test_removed"] = val_test_overlap_removed
    val_stats["final_kept"] = len(val_rows)
    val_stats["final_class_distribution"] = dict(Counter(lbl for _, lbl, _ in val_rows))

    # Remove train-vs-val and train-vs-test overlaps from train
    val_keys = {k for _, _, k in val_rows}
    protected_keys = test_keys | val_keys
    train_rows = [item for item in train_rows_raw if item[2] not in protected_keys]
    train_leakage_removed = len(train_rows_raw) - len(train_rows)
    train_stats["overlap_with_val_or_test_removed"] = train_leakage_removed
    train_stats["final_kept"] = len(train_rows)
    train_stats["final_class_distribution"] = dict(Counter(lbl for _, lbl, _ in train_rows))

    print("\n--- Cross-Split Leakage Removal Summary ---")
    print(f"Validation rows overlapping Test removed: {val_test_overlap_removed} -> Final validation: {len(val_rows)}")
    print(f"Train rows overlapping Val/Test removed:  {train_leakage_removed} -> Final train: {len(train_rows)}")
    print(f"Final Test rows (untouched after dedup):  {len(test_rows)}")

    # Verify zero overlap
    final_train_keys = {k for _, _, k in train_rows}
    final_val_keys = {k for _, _, k in val_rows}
    final_test_keys = {k for _, _, k in test_rows}
    assert len(final_train_keys & final_val_keys) == 0, "Leakage: train & val overlap!"
    assert len(final_train_keys & final_test_keys) == 0, "Leakage: train & test overlap!"
    assert len(final_val_keys & final_test_keys) == 0, "Leakage: val & test overlap!"
    print("Verified 0 overlap across train, validation, and test!")

    # Write processed CSVs
    train_csv = os.path.join(PROCESSED_DIR, "train.csv")
    val_csv = os.path.join(PROCESSED_DIR, "validation.csv")
    test_csv = os.path.join(PROCESSED_DIR, "test.csv")
    write_processed_csv(train_csv, train_rows)
    write_processed_csv(val_csv, val_rows)
    write_processed_csv(test_csv, test_rows)

    report = {
        "source": "https://huggingface.co/datasets/bdstar/Tweets-Sentiment-Analysis",
        "excluded_files": {
            "train/DailyDialog.json": {
                "rows": len(daily_dialog),
                "reason": "Scripted multi-turn dialogue utterances rather than Twitter/social-media posts.",
            }
        },
        "splits": {
            "train": train_stats,
            "validation": val_stats,
            "test": test_stats,
        },
        "output_files": {
            "train": train_csv,
            "validation": val_csv,
            "test": test_csv,
        },
    }
    report_path = os.path.join(PROCESSED_DIR, "data_quality_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print("\nSaved processed CSVs to:", PROCESSED_DIR)
    print("Saved quality report to:", report_path)


if __name__ == "__main__":
    main()
