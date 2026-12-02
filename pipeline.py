"""
pipeline.py  -  prepares the data for the model.

4 steps:
  1. load_events     read the Zeek CSV and clean it
  2. label_events    write "normal" or the attack name on each connection
  3. mark_unknown    put aside suspicious bursts that nobody logged
  4. make_features   turn connections into one row per machine per 10 seconds
"""
import numpy as np
import pandas as pd

# ---------------- settings ----------------
MARGIN = pd.Timedelta(seconds=5)      # attack times in attacks.csv are a few seconds off
WINDOW = "10s"                        # we look at each machine 10 seconds at a time
LAB_HOSTS = ["192.168.56.104", "192.168.56.105"]   # Kali and Ubuntu

# the 11 numbers the model will see for each window
FEATURES = ["n_conn", "n_dst_ports", "n_dst_ips",
            "frac_rej", "frac_s0", "frac_sf", "frac_udp", "frac_icmp",
            "bytes_out", "bytes_in", "mean_dur"]


# ---------------- step 1: load and clean ----------------
def load_events(path):
    ev = pd.read_csv(path, low_memory=False)
    rows_before = len(ev)

    # the time column is text -> turn it into real dates
    ev["ts"] = pd.to_datetime(ev["ts"], utc=True, format="mixed")

    # same connection saved twice -> keep only one
    ev = ev.drop_duplicates(subset=["uid", "ts"])

    # keep only the lab campaign (October rows were old tests)
    ev = ev[ev["ts"] >= "2026-11-14"]

    # number columns: turn them into numbers ("-" becomes empty)
    for col in ["duration", "orig_bytes", "resp_bytes", "orig_pkts", "resp_pkts"]:
        ev[col] = pd.to_numeric(ev[col], errors="coerce")

    removed = rows_before - len(ev)
    print(f"loaded {rows_before} rows, {removed} removed (duplicates + old tests)")

    ev = ev.sort_values("ts")
    ev = ev.reset_index(drop=True)
    return ev


# ---------------- step 2: label ----------------
def label_events(ev, attacks):
    ev = ev.copy()
    ev["label"] = "normal"       # by default, everything is normal
    ev["session"] = "normal"

    # for each attack written in attacks.csv
    for _, attack in attacks.iterrows():
        start = pd.Timestamp(attack["start_time_utc"]) - MARGIN
        end = pd.Timestamp(attack["end_time_utc"]) + MARGIN

        in_time = (ev["ts"] >= start) & (ev["ts"] <= end)

        attacker_to_victim = (ev["src_ip"] == attack["src_ip"]) & (ev["dst_ip"] == attack["dst_ip"])
        victim_to_attacker = (ev["src_ip"] == attack["dst_ip"]) & (ev["dst_ip"] == attack["src_ip"])
        right_machines = attacker_to_victim | victim_to_attacker

        is_attack = in_time & right_machines
        ev.loc[is_attack, "label"] = attack["attack_type"]
        ev.loc[is_attack, "session"] = attack["session_id"]

    return ev


# ---------------- step 3: unknown ----------------
def mark_unknown(ev, min_conn=100):
    """A minute with 100+ 'normal' connections is suspicious:
    probably an attack nobody wrote in attacks.csv. We call it 'unknown'
    so the model never learns it as normal."""
    ev = ev.copy()
    ev["minute"] = ev["ts"].dt.floor("1min")

    normal_rows = ev[ev["label"] == "normal"]
    conn_per_minute = normal_rows.groupby("minute").size()
    busy_minutes = conn_per_minute[conn_per_minute >= min_conn].index

    to_mark = (ev["label"] == "normal") & (ev["minute"].isin(busy_minutes))
    ev.loc[to_mark, "label"] = "unknown"
    ev.loc[to_mark, "session"] = "unknown"

    print(f"{to_mark.sum()} connections in {len(busy_minutes)} unlogged busy minutes marked 'unknown'")
    ev = ev.drop(columns="minute")
    return ev


# ---------------- step 4: features ----------------
def window_label(labels):
    """Label of one window, from the labels of its connections.
    - any 'unknown'           -> 'unknown'
    - half or more are attack -> the most common attack name
    - otherwise               -> 'normal'"""
    if (labels == "unknown").any():
        return "unknown"
    attack_labels = labels[labels != "normal"]
    if len(attack_labels) >= len(labels) / 2:
        return attack_labels.mode().iloc[0]
    return "normal"


def make_features(ev):
    # keep connections started by our 2 lab machines
    ev = ev[ev["src_ip"].isin(LAB_HOSTS)].copy()

    # put each connection in its 10-second box (15:45:47 -> 15:45:40)
    ev["w"] = ev["ts"].dt.floor(WINDOW)

    # 1 / 0 columns, so that the average = the share
    ev["is_rej"] = (ev["conn_state"] == "REJ").astype(int)   # refused (closed port)
    ev["is_s0"] = (ev["conn_state"] == "S0").astype(int)     # no answer at all
    ev["is_sf"] = (ev["conn_state"] == "SF").astype(int)     # normal, finished
    ev["is_udp"] = (ev["proto"] == "udp").astype(int)
    ev["is_icmp"] = (ev["proto"] == "icmp").astype(int)

    # one group = one machine during one 10-second box
    groups = ev.groupby(["src_ip", "w"])

    f = pd.DataFrame()
    f["n_conn"] = groups.size()                       # how many connections
    f["n_dst_ports"] = groups["dst_port"].nunique()   # how many different ports
    f["n_dst_ips"] = groups["dst_ip"].nunique()       # how many different machines
    f["frac_rej"] = groups["is_rej"].mean()           # share refused
    f["frac_s0"] = groups["is_s0"].mean()             # share with no answer
    f["frac_sf"] = groups["is_sf"].mean()             # share normal
    f["frac_udp"] = groups["is_udp"].mean()
    f["frac_icmp"] = groups["is_icmp"].mean()
    f["bytes_out"] = groups["orig_bytes"].sum()       # bytes sent
    f["bytes_in"] = groups["resp_bytes"].sum()        # bytes received
    f["mean_dur"] = groups["duration"].mean().fillna(0)

    # labels of each window
    f["label"] = groups["label"].agg(window_label)
    f["session"] = groups["session"].agg(window_label)

    f = f.reset_index()                       # src_ip and w become normal columns
    f["day"] = f["w"].dt.date.astype(str)
    f["y"] = (~f["label"].isin(["normal", "unknown"])).astype(int)   # 1 = attack, 0 = normal

    # log: a scan has 10,000x more connections than normal -> squeeze the big numbers
    for col in ["n_conn", "n_dst_ports", "n_dst_ips", "bytes_out", "bytes_in"]:
        f[col] = np.log1p(f[col])

    return f
