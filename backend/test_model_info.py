"""
MindText Model Evaluation & Metadata Consistency Verification Test
Verifies mathematical consistency between confusion_matrix, One-vs-Rest counts,
accuracy, macro/weighted F1, per-class metrics, and dataset_split_info.
"""

import json
import math
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
META_PATH = os.path.join(BACKEND_DIR, "models", "model_metadata.json")


def run_consistency_checks():
    assert os.path.exists(META_PATH), f"Missing metadata: {META_PATH}"
    with open(META_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    class_names = data.get("class_names", ["Negative", "Neutral", "Positive"])
    assert class_names == ["Negative", "Neutral", "Positive"], f"Unexpected class order: {class_names}"

    tm = data["test_metrics"]
    cm = tm["confusion_matrix"]
    assert len(cm) == 3 and all(len(row) == 3 for row in cm), "Confusion matrix must be 3x3"

    cm_total = sum(sum(row) for row in cm)
    diag_sum = sum(cm[i][i] for i in range(3))

    split_info = data["dataset_split_info"]
    assert split_info["test_samples"] == cm_total, (
        f"test_samples ({split_info['test_samples']}) != confusion matrix total ({cm_total})"
    )

    expected_acc = diag_sum / cm_total
    assert math.isclose(tm["accuracy"], expected_acc, rel_tol=1e-9, abs_tol=1e-9), (
        f"Accuracy mismatch: metadata={tm['accuracy']} vs diag/total={expected_acc}"
    )

    precs, recs, f1s = [], [], []
    weighted_f1_num = 0.0
    for k, cls_name in enumerate(class_names):
        tp = cm[k][k]
        fp = sum(cm[i][k] for i in range(3) if i != k)
        fn = sum(cm[k][j] for j in range(3) if j != k)
        tn = cm_total - (tp + fp + fn)
        assert tp + tn + fp + fn == cm_total, f"OvR sum mismatch for {cls_name}"

        prec = tp / (tp + fp)
        rec = tp / (tp + fn)
        f1 = (2 * prec * rec) / (prec + rec)
        support = tp + fn

        pc = tm["per_class"][cls_name]
        assert pc["support"] == support, f"{cls_name} support mismatch: {pc['support']} vs {support}"
        assert math.isclose(pc["precision"], prec, rel_tol=1e-9, abs_tol=1e-9), f"{cls_name} precision mismatch"
        assert math.isclose(pc["recall"], rec, rel_tol=1e-9, abs_tol=1e-9), f"{cls_name} recall mismatch"
        assert math.isclose(pc["f1_score"], f1, rel_tol=1e-9, abs_tol=1e-9), f"{cls_name} f1 mismatch"

        precs.append(prec)
        recs.append(rec)
        f1s.append(f1)
        weighted_f1_num += f1 * support

    assert math.isclose(tm["macro_precision"], sum(precs) / 3, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(tm["macro_recall"], sum(recs) / 3, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(tm["macro_f1"], sum(f1s) / 3, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(tm["weighted_f1"], weighted_f1_num / cm_total, rel_tol=1e-9, abs_tol=1e-9)

    print(f"[PASS] Confusion matrix total == test_samples == {cm_total:,}")
    print(f"[PASS] Diagonal sum == {diag_sum:,}; Accuracy == {tm['accuracy']*100:.4f}% ({diag_sum}/{cm_total})")
    print(f"[PASS] Macro F1 == {tm['macro_f1']:.6f}; Weighted F1 == {tm['weighted_f1']:.6f}")
    print("[PASS] All per-class precision, recall, F1, support, and OvR TP+TN+FP+FN sums match exactly!")

    # Verify actual /api/model-info HTTP handler response from app.py
    if BACKEND_DIR not in sys.path:
        sys.path.insert(0, BACKEND_DIR)

    # Allow running endpoint verification even in minimal Python envs lacking optional web deps
    import types
    stubbed = []
    for mod_name in ("flask_cors", "flask_sqlalchemy"):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                m = types.ModuleType(mod_name)
                if mod_name == "flask_cors":
                    m.CORS = lambda *a, **kw: None
                else:
                    class _DummyType:
                        def __init__(self, *a, **kw): pass
                    class _DummyCol:
                        def __init__(self, *a, **kw): pass
                    class _DummyQuery:
                        def filter_by(self, **kw): return self
                        def count(self): return 0
                    class _DummyModel:
                        query = _DummyQuery()
                    class _DummySQLAlchemy:
                        Model = _DummyModel
                        Column = _DummyCol
                        Integer = String = DateTime = Float = Text = Boolean = JSON = _DummyType
                        def ForeignKey(self, *a, **kw): return None
                        def relationship(self, *a, **kw): return None
                        def init_app(self, app): pass
                        def create_all(self): pass
                    m.SQLAlchemy = _DummySQLAlchemy
                sys.modules[mod_name] = m
                stubbed.append(mod_name)

    try:
        import app as app_module
        flask_app = app_module.create_app({"TESTING": True})
        client = flask_app.test_client()
        resp = client.get("/api/model-info")
        assert resp.status_code == 200, f"Expected 200 from /api/model-info, got {resp.status_code}"
        payload = resp.get_json()
        assert payload["success"] is True
        api_data = payload["data"]
        assert api_data["dataset_split_info"]["test_samples"] == cm_total
        assert math.isclose(api_data["test_metrics"]["accuracy"], expected_acc, rel_tol=1e-9)
        for cls_name in class_names:
            ovr_cls = api_data["one_vs_rest"][cls_name]
            assert ovr_cls["tp"] + ovr_cls["tn"] + ovr_cls["fp"] + ovr_cls["fn"] == cm_total
        actual_sum = sum(item["actual"] for item in api_data["actual_vs_predicted"])
        pred_sum = sum(item["predicted"] for item in api_data["actual_vs_predicted"])
        assert actual_sum == cm_total and pred_sum == cm_total
        print(f"[PASS] /api/model-info endpoint returned HTTP 200 with consistent metrics for {cm_total:,} samples")
    finally:
        for mod_name in stubbed:
            sys.modules.pop(mod_name, None)

    return 0


if __name__ == "__main__":
    sys.exit(run_consistency_checks())
