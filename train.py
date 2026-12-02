"""
train.py  -  trains and compares 4 methods.   Run:  python train.py

  1. a rule written by hand    (>20 ports in 10 s = alert)
  2. Isolation Forest          unsupervised: learns only normal traffic
  3. LOF                       unsupervised: learns only normal traffic
  4. Random Forest             supervised: learns from the labels (just to compare)
"""
import json
import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import IsolationForest, RandomForestClassifier
from sklearn.neighbors import LocalOutlierFactor
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline
from sklearn.model_selection import GroupKFold
from sklearn.metrics import confusion_matrix

from pipeline import load_events, label_events, mark_unknown, make_features, FEATURES


# =============== 1. prepare the data (pipeline.py) ===============
ev = load_events("data/network_events.csv")
attacks = pd.read_csv("data/attacks.csv")
ev = label_events(ev, attacks)
ev = mark_unknown(ev)
f = make_features(ev)

f = f[f["label"] != "unknown"]          # we don't use the unknown windows at all
f = f.reset_index(drop=True)

X = f[FEATURES]      # the 11 numbers
y = f["y"]           # the answer: 1 = attack, 0 = normal
print(f"\nwindows used: {len(f)}  (normal {(y == 0).sum()}, attack {(y == 1).sum()})\n")

# "group" = machine + day + hour. Windows of the same group stay together
# (in train OR in test, never both), so the test is fair.
hour_group = f["src_ip"] + "_" + f["w"].dt.strftime("%d%H")


# =============== helper: compute the scores ===============
results = {}

def score(name, y_true, y_pred):
    tn, fp, fn, tp = confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel()
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0   # when it alerts, is it right?
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0      # how many attacks it finds
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0
    results[name] = {
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "f1": round(f1, 3),
        "false_alarms": int(fp),   # normal but flagged
        "missed": int(fn),         # attack but not flagged
        "caught": int(tp),         # attack and flagged
    }


# =============== helper: test an unsupervised model fairly ===============
def test_unsupervised(name, new_model):
    """
    We cut the NORMAL windows into 5 parts.  5 rounds:
      - train on 4 parts (normal only, never attacks)
      - threshold = the score that only 5% of these training windows pass
      - test on the 5th part (normal windows never seen) -> false alarms
      - test on all attack windows -> each round gives a vote
    An attack window is flagged if 3 or more of the 5 rounds flag it.
    """
    normal_rows = f.index[y == 0]
    attack_rows = f.index[y == 1]

    prediction = pd.Series(0, index=f.index)
    votes = np.zeros(len(attack_rows))

    folds = GroupKFold(n_splits=5).split(normal_rows, groups=hour_group[normal_rows])
    for train_part, test_part in folds:
        train_rows = normal_rows[train_part]
        test_rows = normal_rows[test_part]

        model = new_model()
        model.fit(X.loc[train_rows])

        # score_samples: high = normal.  We put a minus so that high = strange.
        train_scores = -model.score_samples(X.loc[train_rows])
        threshold = np.quantile(train_scores, 0.95)

        test_scores = -model.score_samples(X.loc[test_rows])
        prediction.loc[test_rows] = (test_scores > threshold).astype(int)

        attack_scores = -model.score_samples(X.loc[attack_rows])
        votes = votes + (attack_scores > threshold)

    prediction.loc[attack_rows] = (votes >= 3).astype(int)
    score(name, y, prediction)
    return prediction


def new_isolation_forest():
    return IsolationForest(n_estimators=200, random_state=42)

def new_lof():
    # LOF uses distances, so the columns must be on the same scale first
    return make_pipeline(StandardScaler(), LocalOutlierFactor(n_neighbors=10, novelty=True))


# =============== method 1: the rule ===============
n_ports = np.expm1(f["n_dst_ports"])          # undo the log to get the real number
rule_pred = (n_ports > 20).astype(int)
score("rule (>20 ports / 10 s)", y, rule_pred)

# =============== method 2 and 3: unsupervised ===============
iso_pred = test_unsupervised("isolation_forest", new_isolation_forest)
lof_pred = test_unsupervised("lof", new_lof)

# =============== method 4: Random Forest (supervised) ===============
# one attack session is never in train AND test at the same time
rf_groups = np.where(y == 1, f["session"], "normal_" + hour_group)
rf_pred = np.zeros(len(f), dtype=int)

for train_rows, test_rows in GroupKFold(n_splits=5).split(X, y, rf_groups):
    rf = RandomForestClassifier(n_estimators=200, class_weight="balanced", random_state=42)
    rf.fit(X.iloc[train_rows], y.iloc[train_rows])
    rf_pred[test_rows] = rf.predict(X.iloc[test_rows])

score("random_forest (supervised)", y, rf_pred)


# =============== show the results ===============
table = pd.DataFrame(results).T
print(table.to_string())

f["rule_alert"] = rule_pred
f["iso_alert"] = iso_pred
f["lof_alert"] = lof_pred
f["rf_alert"] = rf_pred
print("\nshare of windows flagged, by true label:")
per_label = f.groupby("label")[["rule_alert", "iso_alert", "lof_alert", "rf_alert"]].mean()
print(per_label.round(2).to_string())


# =============== final model for the demo (for Thomas) ===============
# Isolation Forest trained on ALL normal windows
X_normal = X[y == 0]
final_model = new_isolation_forest()
final_model.fit(X_normal)
final_threshold = np.quantile(-final_model.score_samples(X_normal), 0.95)

joblib.dump(final_model, "model_isolation_forest.joblib")

info = {
    "model": "IsolationForest",
    "features": FEATURES,
    "window": "10s",
    "threshold": float(final_threshold),
    "score": "-score_samples, alert if > threshold",
    "trained_on": "normal windows, lab campaign 14-15 Nov 2026",
    "sklearn": sklearn.__version__,
    "metrics": results,
}
with open("model_metadata.json", "w") as file:
    json.dump(info, file, indent=2)

table.to_csv("results.csv")
f.to_csv("windows_with_predictions.csv", index=False)
print("\nsaved: model_isolation_forest.joblib, model_metadata.json, results.csv")
