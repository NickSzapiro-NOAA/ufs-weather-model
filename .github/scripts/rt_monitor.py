"""
Multi-test, multi-platform runtime competition and contention analysis for
ufs-weather-model issue #3438, focused on runtimes reduced with
ufs.configure.s2sw_nothr.IN in PR #3369.
"""

import argparse
import os
import re
import subprocess
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import numpy as np
import pandas as pd

REPO_URL = "https://github.com/ufs-community/ufs-weather-model.git"
DEFAULT_BRANCH = "develop"
DEFAULT_PR_TARGET = "3369"
DEFAULT_CONFIG_PATTERN = "ufs.configure.s2sw_nothr.IN"

PLATFORM_STYLES = {
    "hera":     {"ls": "-",  "marker": "o"},
    "orion":    {"ls": "--", "marker": "s"},
    "hercules": {"ls": "-.", "marker": "^"},
    "gaeac6":   {"ls": ":",  "marker": "D"},
    "wcoss2":   {"ls": (0, (3, 1, 1, 1)), "marker": "v"},
    "ursa":     {"ls": (0, (5, 2)), "marker": "P"},
}
FALLBACK_STYLES = [
    {"ls": "-", "marker": "X"},
    {"ls": "--", "marker": "*"},
    {"ls": ":", "marker": "p"},
]


def run_git(args, cwd):
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip()


def ensure_repo(repo_dir, branch):
    if repo_dir.resolve() == Path(".").resolve() and (repo_dir / ".git").exists():
        return
    if not repo_dir.exists():
        subprocess.run(["git", "clone", REPO_URL, str(repo_dir)], check=True)
    else:
        run_git(["fetch", "origin", branch], cwd=repo_dir)


def find_pr_commit(repo_dir, branch, pr_number):
    out = run_git(
        ["log", branch, f"--grep=#{pr_number}", "-n", "1", "--format=%H|%cI"],
        cwd=repo_dir,
    )
    if not out:
        return None, None
    sha, date_str = out.split("|", 1)
    return sha, pd.to_datetime(date_str)


def discover_s2sw_nothr_tests(repo_dir, branch, pattern=DEFAULT_CONFIG_PATTERN):
    out = run_git(["grep", "-l", pattern, branch, "--", "tests/tests/"], cwd=repo_dir)
    tests = [Path(line.split(":", 1)[-1]).name for line in out.splitlines() if ":" in line]
    return sorted(set(tests))


def parse_runtime_seconds(log_line):
    m_hms = re.search(r"\b(\d+):(\d{2}):(\d{2})\b", log_line)
    if m_hms:
        h, m, s = map(int, m_hms.groups())
        return h * 3600 + m * 60 + s

    m_sec = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:s|sec|seconds)\b", log_line, re.I)
    if m_sec:
        return float(m_sec.group(1))
    return None


def scrape_platform_logs(repo_dir, branch, tests, platforms, since_date):
    records = []
    for platform in platforms:
        log_path = f"tests/logs/RegressionTests_{platform}.log"
        commits_raw = run_git(
            ["log", branch, f"--since={since_date}", "--format=%H|%cI|%s", "--", log_path],
            cwd=repo_dir,
        )
        if not commits_raw:
            print(f"[warn] No commits found for {log_path} since {since_date}")
            continue

        for entry in commits_raw.splitlines():
            sha, date_str, subject = entry.split("|", 2)
            pr_match = re.search(r"#(\d+)", subject)
            pr_num = pr_match.group(1) if pr_match else ""

            log_text = run_git(["show", f"{sha}:{log_path}"], cwd=repo_dir)
            if not log_text:
                continue

            for line in log_text.splitlines():
                for test in tests:
                    if f"'{test}'" in line or f" {test} " in line:
                        runtime = parse_runtime_seconds(line)
                        if runtime is not None:
                            records.append({
                                "platform": platform,
                                "commit": sha[:8],
                                "date": pd.to_datetime(date_str),
                                "pr": pr_num,
                                "test": test,
                                "runtime_s": runtime,
                            })
    return pd.DataFrame(records)


def get_platform_style(platform, idx):
    return PLATFORM_STYLES.get(platform, FALLBACK_STYLES[idx % len(FALLBACK_STYLES)])


def iqr(series):
    return series.quantile(0.75) - series.quantile(0.25)


def compute_rolling_stats(grp, window):
    grp = grp.sort_values("date").copy()
    min_p = max(2, window // 2)
    roll = grp["runtime_s"].rolling(window=window, min_periods=min_p)
    grp["q25"] = roll.quantile(0.25)
    grp["q50"] = roll.median()
    grp["q75"] = roll.quantile(0.75)
    grp["iqr_s"] = grp["q75"] - grp["q25"]
    grp["rel_iqr_pct"] = np.where(grp["q50"] > 0, (grp["iqr_s"] / grp["q50"]) * 100.0, np.nan)
    return grp


def summarize_and_plot(
    df,
    pr_date,
    pr_target,
    out_prefix="rt_competition_multi",
    iqr_window=5,
    show_iqr_band=False,
):
    if df.empty:
        print("No matching log entries found. Check platform names, test names, or time regex.")
        return

    pre_label = f"Pre-#{pr_target}"
    post_label = f"Post-#{pr_target}"
    df["period"] = df["date"].apply(
        lambda d: post_label if (pr_date is not None and d >= pr_date) else pre_label
    )

    # Summary table: Medians, Delta, %, and IQR (spread)
    med = df.pivot_table(
        index=["test", "platform"], columns="period", values="runtime_s", aggfunc="median"
    )
    spread = df.pivot_table(
        index=["test", "platform"], columns="period", values="runtime_s", aggfunc=iqr
    )
    cnt = df.pivot_table(
        index=["test", "platform"], columns="period", values="runtime_s", aggfunc="count"
    )

    summary = med.copy()
    if pre_label in summary.columns and post_label in summary.columns:
        summary["Delta (s)"] = summary[post_label] - summary[pre_label]
        summary["Change (%)"] = (summary["Delta (s)"] / summary[pre_label]) * 100.0
    for col in spread.columns:
        summary[f"IQR {col} (s)"] = spread[col]
    for col in cnt.columns:
        summary[f"N ({col})"] = cnt[col]

    md_table = summary.round(1).to_markdown()
    print("\n=== Multi-Platform Runtime & Contention Summary (seconds) ===")
    print(md_table)

    step_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as f:
            f.write(f"### Ultralow RT Runtime & Contention Summary (PR #{pr_target})\n\n{md_table}\n")

    csv_path = f"{out_prefix}.csv"
    df.to_csv(csv_path, index=False)

    tests = sorted(df["test"].unique())
    platforms = sorted(df["platform"].unique())
    cmap = plt.get_cmap("tab10")
    test_colors = {t: cmap(i % 10) for i, t in enumerate(tests)}
    plat_styles = {p: get_platform_style(p, i) for i, p in enumerate(platforms)}

    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1,
        figsize=(13, 12.5),
        gridspec_kw={"height_ratios": [1.3, 1.0, 1.0]},
        constrained_layout=True,
    )

    # --- Panel 1: Time series (+ optional rolling IQR band) ---
    # --- Panel 3: Rolling Relative IQR (%) to highlight node contention ---
    for (test, platform), grp in df.groupby(["test", "platform"]):
        stats = compute_rolling_stats(grp, window=iqr_window)
        style = plat_styles[platform]
        color = test_colors[test]

        ax1.plot(
            stats["date"],
            stats["runtime_s"],
            color=color,
            linestyle=style["ls"],
            marker=style["marker"],
            markersize=4,
            linewidth=1.5,
            alpha=0.85,
        )
        if show_iqr_band:
            ax1.fill_between(
                stats["date"],
                stats["q25"],
                stats["q75"],
                color=color,
                alpha=0.14,
                linewidth=0,
            )

        ax3.plot(
            stats["date"],
            stats["rel_iqr_pct"],
            color=color,
            linestyle=style["ls"],
            marker=style["marker"],
            markersize=3.5,
            linewidth=1.5,
            alpha=0.85,
        )

    if pr_date is not None:
        for ax in (ax1, ax3):
            ax.axvline(pr_date, color="crimson", linestyle="--", linewidth=1.5)
        ax1.text(
            pr_date, ax1.get
