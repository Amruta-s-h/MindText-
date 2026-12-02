"""
MindText - Machine Learning Training Pipeline
Dataset: bdstar/Tweets-Sentiment-Analysis (Hugging Face)
         Processed splits in datasets/processed/{train,validation,test}.csv
Model: TF-IDF Vectorization + Logistic Regression Classifier
"""

import os
import sys
import json
import time
import shutil
from datetime import datetime, timezone
import numpy as np
import pandas as pd
import joblib
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.metrics import (
    accuracy_score,
    precision_score,
    recall_score,
    f1_score,
    classification_report,
    confusion_matrix
)

# Add parent directory to path to import text_cleaner
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(CURRENT_DIR)
PROJECT_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from services.text_cleaner import clean_text

# Label Mapping preserved across entire MindText platform (3 classes)
LABEL_MAPPING = {
    0: "Negative",
    1: "Neutral",
    2: "Positive"
}
STRING_TO_ID = {
    "negative": 0,
    "neutral": 1,
    "positive": 2
}
CLASS_NAMES = [LABEL_MAPPING[i] for i in sorted(LABEL_MAPPING.keys())]

# Directories
PROCESSED_DATASET_DIR = os.path.join(PROJECT_DIR, "datasets", "processed")
MODELS_DIR = os.path.join(BACKEND_DIR, "models")
BACKUP_DIR = os.path.join(MODELS_DIR, "backup_tweeteval")
os.makedirs(PROCESSED_DATASET_DIR, exist_ok=True)
os.makedirs(MODELS_DIR, exist_ok=True)

# Random Seed for Reproducibility
RANDOM_SEED = 42

# Tuned TF-IDF configuration (validated on validation.csv)
TFIDF_CONFIG = {
    "ngram_range": (1, 3),
    "max_features": 100000,
    "sublinear_tf": True,
    "min_df": 5,
    "strip_accents": "unicode",
    "token_pattern": r"(?u)\b\w+\b|[!?]+|[:;][-']?[)D(Pp/]+"
}


def load_processed_splits():
    """
    Loads the leak-free processed CSV splits from datasets/processed/.
    Runs prepare_hf_dataset.py automatically if CSVs do not yet exist.
    """
    print("[1/6] Loading processed Hugging Face dataset splits...")
    train_path = os.path.join(PROCESSED_DATASET_DIR, "train.csv")
    val_path = os.path.join(PROCESSED_DATASET_DIR, "validation.csv")
    test_path = os.path.join(PROCESSED_DATASET_DIR, "test.csv")

    if not (os.path.exists(train_path) and os.path.exists(val_path) and os.path.exists(test_path)):
        from ml.prepare_hf_dataset import main as prepare_main
        prepare_main()

    train_df = pd.read_csv(train_path)
    val_df = pd.read_csv(val_path)
    test_df = pd.read_csv(test_path)

    print(f"  * Train samples:      {len(train_df):,}")
    print(f"  * Validation samples: {len(val_df):,}")
    print(f"  * Test samples:       {len(test_df):,}")

    return train_df, val_df, test_df


def preprocess_splits(train_df, val_df, test_df):
    """
    Cleans text across train, validation, and test splits consistently without data leakage.
    """
    print("[2/6] Preprocessing text data across splits...")
    start_time = time.time()

    def process_df(df):
        cleaned_texts = [clean_text(t) for t in df["text"].astype(str)]
        labels = df["label"].astype(str).str.strip().str.lower().map(STRING_TO_ID).to_numpy()
        return cleaned_texts, labels

    X_train, y_train = process_df(train_df)
    X_val, y_val = process_df(val_df)
    X_test, y_test = process_df(test_df)

    print(f"  * Preprocessing finished in {time.time() - start_time:.2f}s")
    print("  * Class distribution in training set:")
    for label_idx, label_name in LABEL_MAPPING.items():
        count = int(np.sum(y_train == label_idx))
        pct = (count / len(y_train)) * 100
        print(f"    - [{label_idx}] {label_name:8s}: {count:7d} ({pct:.1f}%)")

    return X_train, y_train, X_val, y_val, X_test, y_test


def tune_and_train_model(X_train, y_train, X_val, y_val):
    """
    Fits TF-IDF strictly on training data, tunes Logistic Regression regularization C
    on the validation split, and trains the final Logistic Regression classifier.
    """
    print("[3/6] Setting up TF-IDF Vectorizer and tuning Logistic Regression...")

    vectorizer = TfidfVectorizer(**TFIDF_CONFIG)

    print("  * Fitting TF-IDF Vectorizer on training split only (preventing data leakage)...")
    t_vec = time.time()
    X_train_vec = vectorizer.fit_transform(X_train)
    X_val_vec = vectorizer.transform(X_val)
    print(f"  * TF-IDF vocab size: {len(vectorizer.vocabulary_):,} (fit in {time.time() - t_vec:.1f}s)")

    candidate_c_values = [0.5, 1.0, 2.0, 5.0]
    best_c = 1.0
    best_val_macro_f1 = -1.0
    tuning_results = []

    print("  * Evaluating candidate hyperparameters on validation split:")
    for c_val in candidate_c_values:
        clf = LogisticRegression(
            C=c_val,
            max_iter=500,
            tol=1e-3,
            solver="saga",
            random_state=RANDOM_SEED
        )
        clf.fit(X_train_vec, y_train)
        val_preds = clf.predict(X_val_vec)
        val_acc = accuracy_score(y_val, val_preds)
        val_macro_f1 = f1_score(y_val, val_preds, average="macro")

        print(f"    - C={c_val:4.1f} | Val Accuracy: {val_acc:.4f} | Val Macro F1: {val_macro_f1:.4f}")
        tuning_results.append({
            "C": float(c_val),
            "val_accuracy": float(val_acc),
            "val_macro_f1": float(val_macro_f1)
        })

        if val_macro_f1 > best_val_macro_f1:
            best_val_macro_f1 = val_macro_f1
            best_c = c_val

    print(f"  * Best hyperparameter selected: C={best_c} (Validation Macro F1: {best_val_macro_f1:.4f})")

    # Retrain final classifier with tight tolerance and full max_iter
    print(f"[4/6] Training final Logistic Regression classifier with C={best_c}...")
    final_classifier = LogisticRegression(
        C=best_c,
        max_iter=1000,
        tol=1e-4,
        solver="saga",
        random_state=RANDOM_SEED
    )
    final_classifier.fit(X_train_vec, y_train)

    pipeline = Pipeline([
        ("tfidf", vectorizer),
        ("classifier", final_classifier)
    ])

    return pipeline, vectorizer, final_classifier, best_c, tuning_results


def evaluate_on_test_set(pipeline, X_test, y_test, split_title="HUGGING FACE TEST SPLIT"):
    """
    Evaluates a pipeline on an unseen test split and returns structured metrics.
    """
    print(f"[5/6] Evaluating pipeline on {split_title} ({len(y_test):,} samples)...")
    test_preds = pipeline.predict(X_test)

    test_accuracy = accuracy_score(y_test, test_preds)
    test_macro_prec = precision_score(y_test, test_preds, average="macro")
    test_macro_rec = recall_score(y_test, test_preds, average="macro")
    test_macro_f1 = f1_score(y_test, test_preds, average="macro")
    test_weighted_f1 = f1_score(y_test, test_preds, average="weighted")
    conf_matrix = confusion_matrix(y_test, test_preds)

    report_dict = classification_report(
        y_test,
        test_preds,
        target_names=CLASS_NAMES,
        output_dict=True
    )
    report_text = classification_report(
        y_test,
        test_preds,
        target_names=CLASS_NAMES,
        digits=4
    )

    print("\n" + "=" * 65)
    print(f"  {split_title:^61s}  ")
    print("=" * 65)
    print(report_text)
    print("-" * 65)
    print(f" Overall Test Accuracy: {test_accuracy * 100:.2f}%")
    print(f" Macro Precision:       {test_macro_prec:.4f}")
    print(f" Macro Recall:          {test_macro_rec:.4f}")
    print(f" Macro F1-Score:        {test_macro_f1:.4f}")
    print(f" Weighted F1-Score:     {test_weighted_f1:.4f}")
    print("-" * 65)
    print(" Confusion Matrix (Rows = Actual, Columns = Predicted):")
    print("            Pred Neg  Pred Neu  Pred Pos")
    for idx, row in enumerate(conf_matrix):
        print(f" Actual {CLASS_NAMES[idx]:4s}:  {row[0]:7d}   {row[1]:7d}   {row[2]:7d}")
    print("=" * 65 + "\n")

    return {
        "accuracy": float(test_accuracy),
        "macro_precision": float(test_macro_prec),
        "macro_recall": float(test_macro_rec),
        "macro_f1": float(test_macro_f1),
        "weighted_f1": float(test_weighted_f1),
        "confusion_matrix": conf_matrix.tolist(),
        "per_class": {
            name: {
                "precision": float(report_dict[name]["precision"]),
                "recall": float(report_dict[name]["recall"]),
                "f1_score": float(report_dict[name]["f1-score"]),
                "support": int(report_dict[name]["support"])
            }
            for name in CLASS_NAMES
        }
    }


def backup_existing_artifacts():
    """Preserves original model files in backend/models/backup_tweeteval/ if not already backed up."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    for fname in [
        "sentiment_pipeline.joblib",
        "tfidf_vectorizer.joblib",
        "sentiment_model.joblib",
        "model_metadata.json",
    ]:
        src = os.path.join(MODELS_DIR, fname)
        dst = os.path.join(BACKUP_DIR, fname)
        if os.path.exists(src) and not os.path.exists(dst):
            shutil.copy2(src, dst)
            print(f"  * Backed up original {fname} -> {dst}")


def save_artifacts(pipeline, vectorizer, classifier, best_c, tuning_results, metrics, train_count, val_count):
    """
    Saves trained pipeline, individual components, and metadata to backend/models/.
    """
    print("[6/6] Saving trained model artifacts to backend/models/...")
    backup_existing_artifacts()

    pipeline_path = os.path.join(MODELS_DIR, "sentiment_pipeline.joblib")
    vectorizer_path = os.path.join(MODELS_DIR, "tfidf_vectorizer.joblib")
    model_path = os.path.join(MODELS_DIR, "sentiment_model.joblib")
    metadata_path = os.path.join(MODELS_DIR, "model_metadata.json")

    joblib.dump(pipeline, pipeline_path)
    joblib.dump(vectorizer, vectorizer_path)
    joblib.dump(classifier, model_path)

    metadata = {
        "model_name": "TF-IDF + Logistic Regression Sentiment Classifier",
        "dataset": "Tweets-Sentiment-Analysis (bdstar / Hugging Face)",
        "label_mapping": LABEL_MAPPING,
        "class_names": CLASS_NAMES,
        "random_seed": RANDOM_SEED,
        "preprocessing": {
            "cleaner": "services.text_cleaner.clean_text",
            "html_unescape": True,
            "strip_urls": True,
            "strip_mentions": True,
            "strip_hashtag_symbol": True,
            "normalize_repeated_chars": True,
        },
        "hyperparameters": {
            "best_c": best_c,
            "max_features": TFIDF_CONFIG["max_features"],
            "ngram_range": list(TFIDF_CONFIG["ngram_range"]),
            "min_df": TFIDF_CONFIG["min_df"],
            "sublinear_tf": TFIDF_CONFIG["sublinear_tf"],
            "token_pattern": TFIDF_CONFIG["token_pattern"],
            "class_weight": None,
            "solver": "saga",
            "max_iter": 1000
        },
        "tuning_history": tuning_results,
        "test_metrics": metrics,
        "dataset_split_info": {
            "dataset": "Tweets-Sentiment-Analysis (processed, leak-free)",
            "source": "Hugging Face (bdstar/Tweets-Sentiment-Analysis)",
            "train_samples": int(train_count),
            "validation_samples": int(val_count),
            "test_samples": int(sum(sum(r) for r in metrics["confusion_matrix"])),
            "classes": CLASS_NAMES,
        },
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "artifacts": {
            "pipeline": "sentiment_pipeline.joblib",
            "vectorizer": "tfidf_vectorizer.joblib",
            "classifier": "sentiment_model.joblib"
        }
    }

    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)

    print(f"  ✓ Full Pipeline saved to: {pipeline_path}")
    print(f"  ✓ TF-IDF Vectorizer saved to: {vectorizer_path}")
    print(f"  ✓ Classifier saved to: {model_path}")
    print(f"  ✓ Metadata & Evaluation saved to: {metadata_path}")

    print("\n[Sanity Check] Verifying loaded pipeline with sample sentences:")
    loaded_pipe = joblib.load(pipeline_path)
    sample_tests = [
        "I absolutely love this new update! Everything works smoothly and looks gorgeous.",
        "The flight was delayed by 4 hours and the customer support was completely unhelpful.",
        "The package arrived today as scheduled according to the tracking number.",
        "smh lol this app is trash :(",
        "I do not hate it, it is actually not bad at all.",
    ]
    for sample in sample_tests:
        cleaned = clean_text(sample)
        pred_idx = loaded_pipe.predict([cleaned])[0]
        probs = loaded_pipe.predict_proba([cleaned])[0]
        sentiment_label = LABEL_MAPPING[pred_idx]
        confidence = probs[pred_idx] * 100
        print(f"  Text: \"{sample}\"")
        print(f"  -> Predicted: {sentiment_label} (Confidence: {confidence:.1f}%) [Neg: {probs[0]*100:.1f}%, Neu: {probs[1]*100:.1f}%, Pos: {probs[2]*100:.1f}%]\n")

    print("Pipeline training, evaluation, and serialization completed successfully!")


def main():
    train_df, val_df, test_df = load_processed_splits()
    X_train, y_train, X_val, y_val, X_test, y_test = preprocess_splits(train_df, val_df, test_df)
    pipeline, vectorizer, classifier, best_c, tuning_results = tune_and_train_model(
        X_train, y_train, X_val, y_val
    )
    metrics = evaluate_on_test_set(pipeline, X_test, y_test)
    save_artifacts(
        pipeline,
        vectorizer,
        classifier,
        best_c,
        tuning_results,
        metrics,
        train_count=len(X_train),
        val_count=len(X_val),
    )


if __name__ == "__main__":
    main()
