"""
Multi-test, multi-platform runtime competition and contention monitor for
ufs-weather-model (issue #3438 / PR #3369).
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # Safe for headless CI runners

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import numpy as np
import pandas as pd

REPO_URL = "https://github.com/ufs-community/ufs-weather-model.git"
DEFAULT_BRANCH = "HEAD"
DEFAULT_PR_TARGET = "3369"
DEFAULT_PLATFORMS = "ursa,orion,hercules,gaeac6"
DEFAULT_TESTS = (
    "cpld_control_c48_5deg,"
    "cpld_control_c24_5deg,"
    "cpld_control_c24_9deg,"
    "cpld_control_c12_9deg"
)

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
    if res.returncode != 0:
        print(f"[git warn] git {' '.join(args)} -> {res.stderr.strip()}", file=sys.stderr)
    return res.stdout.strip()


def ensure_repo(repo_dir, branch):
    if repo_dir.resolve() == Path(".").resolve() and (repo_dir / ".git").exists():
        return
    if not repo_dir.exists():
        subprocess.run(["git", "clone", REPO_URL, str(repo_dir)], check=True)
    elif branch != "HEAD":
        run_git(["fetch", "origin", branch], cwd=repo_dir)


def find_pr_commit(repo_dir, branch, pr_number):
    out = run_git(
        ["log", branch, f"--grep=#{pr_number}", "-n", "1", "--format=%H|%cI"],
        cwd=repo_dir,
    )
    if not out or "|" not in out:
        return None, None
    sha, date_str = out.split("|", 1)
    return sha, pd.to_datetime(date_str, utc=True)


def parse_runtime_seconds(log_line):
    # 1. HH:MM:SS
    m_hms = re.search(r"\b(\d+):(\d{2}):(\d{2})\b", log_line)
    if m_hms:
        h, m, s = map(int, m_hms.groups())
        return float(h * 3600 + m * 60 + s)

    # 2. MM:SS (common in rt.sh logs)
    m_ms = re.search(r"\b(\d+):(\d{2})\b", log_line)
    if m_ms:
        m, s = map(int, m_ms.groups())
        return float(m * 60 + s)

    # 3. Explicit seconds: "123s", "123.4 sec", "123 seconds"
    m_sec = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:s|sec|seconds)\b", log_line, re.I)
    if m_sec:
        return float(m_sec.group(1))

    # 4. Parenthesized or bracketed bare number: "( 123 )" or "[123.4]"
    m_paren = re.search(r"[\(\[]\s*(\d+(?:\.\d+)?)\s*[\)\]]", log_line)
    if m_paren:
        return float(m_paren.group(1))

    return None


def scrape_platform_logs(repo_dir, branch, tests, platforms, since_date):
    records = []
    matched_but_unparsed = []
    sample_raw_lines = []

    test_patterns = {
        t: re.compile(rf"['\s]{re.escape(t)}(?:_[A-Za-z0-9]+)?['\s]")
        for t in tests
    }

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
            parts = entry.split("|", 2)
            if len(parts) < 3:
                continue
            sha, date_str, subject = parts
            pr_match = re.search(r"#(\d+)", subject)
            pr_num = pr_match.group(1) if pr_match else ""
            commit_dt = pd.to_datetime(date_str, utc=True)

            log_text = run_git(["show", f"{sha}:{log_path}"], cwd=repo_dir)
            if not log_text:
                continue

            if not sample_raw_lines:
                sample_raw_lines = [
                    l for l in log_text.splitlines() if "PASS" in l or "cpld_" in l
                ][:5]

            for line in log_text.splitlines():
                for test, pat in test_patterns.items():
                    if pat.search(line):
                        runtime = parse_runtime_seconds(line)
                        if runtime is not None:
                            records.append({
                                "platform": platform,
                                "commit": sha[:8],
                                "date": commit_dt,
                                "pr": pr_num,
                                "test": test,
                                "runtime_s": runtime,
                            })
                        elif len(matched_but_unparsed) < 5:
                            matched_but_unparsed.append(f"[{platform}] {line}")

    if not records:
        if matched_but_unparsed:
            print("[debug] Test lines matched, but runtime regex failed on:")
            for l in matched_but_unparsed:
                print("  ", l)
        elif sample_raw_lines:
            print("[debug] No test names matched. Sample lines from log:")
            for l in sample_raw_lines:
                print("  ", l)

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
    grp["rel_iqr_pct"] = np.where(
        grp["q50"] > 0, (grp["iqr_s"] / grp["q50"]) * 100.0, np.nan
    )
    return grp


def summarize_and_plot(
    df,
    pr_date,
    pr_target,
    out_prefix="rt_monitor",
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
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(f"### RT Monitor Summary (PR #{pr_target})\n\n{md_table}\n")

    csv_path = f"{out_prefix}.csv"
    df.to_csv(csv_path, index=False)

    tests = sorted(df["test"].unique())
    platforms = sorted(df["platform"].unique())
    cmap = plt.get_cmap("tab10")
    test_colors = {t: cmap(i % 10) for i, t in enumerate(tests)}
    plat_styles = {p: get_platform_style(p, i) for i, p in enumerate(platforms)}

    fig, (ax1, ax2, ax3) = plt.subplots(
        3,
        1,
        figsize=(13, 12.5),
        gridspec_kw={"height_ratios": [1.3, 1.0, 1.0]},
        constrained_layout=True,
    )

    # --- Panel 1 (Time Series) & Panel 3 (Rolling Relative IQR) ---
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
            pr_date,
            0.98,
            f" PR #{pr_target}",
            transform=ax1.get_xaxis_transform(),
            color="crimson",
            va="top",
            ha="left",
            fontsize=9,
            fontweight="bold",
        )

    band_note = f" (with {iqr_window}-run IQR band)" if show_iqr_band else ""
    ax1.set_title(f"RT Runtimes Across Platforms{band_note}")
    ax1.set_ylabel("Runtime (s)")
    ax1.grid(True, alpha=0.3)

    test_handles = [
        Line2D([0], [0], color=test_colors[t], lw=2.5, label=t) for t in tests
    ]
    plat_handles = [
        Line2D(
            [0],
            [0],
            color="black",
            lw=1.5,
            linestyle=plat_styles[p]["ls"],
            marker=plat_styles[p]["marker"],
            markersize=5,
            label=p,
        )
        for p in platforms
    ]
    leg_tests = ax1.legend(
        handles=test_handles,
        title="Tests (color)",
        loc="upper left",
        bbox_to_anchor=(1.01, 1.0),
        fontsize="small",
    )
    ax1.add_artist(leg_tests)
    ax1.legend(
        handles=plat_handles,
        title="Platforms (style)",
        loc="lower left",
        bbox_to_anchor=(1.01, 0.0),
        fontsize="small",
    )

    # --- Panel 2: Dodged horizontal dumbbell plot (Pre vs Post median) ---
    y_base = np.arange(len(tests))
    offsets = (
        np.linspace(-0.25, 0.25, len(platforms)) if len(platforms) > 1 else [0.0]
    )

    for t_idx, test in enumerate(tests):
        for p_idx, platform in enumerate(platforms):
            if (test, platform) not in med.index:
                continue
            row = med.loc[(test, platform)]
            y = y_base[t_idx] + offsets[p_idx]
            color = test_colors[test]
            marker = plat_styles[platform]["marker"]

            pre_val = row.get(pre_label, np.nan)
            post_val = row.get(post_label, np.nan)

            if pd.notna(pre_val) and pd.notna(post_val):
                ax2.plot([pre_val, post_val], [y, y], color=color, lw=1.8, alpha=0.7)
            if pd.notna(pre_val):
                ax2.scatter(
                    pre_val,
                    y,
                    facecolors="white",
                    edgecolors=color,
                    marker=marker,
                    s=55,
                    linewidths=1.5,
                    zorder=3,
                )
            if pd.notna(post_val):
                ax2.scatter(
                    post_val,
                    y,
                    facecolors=color,
                    edgecolors=color,
                    marker=marker,
                    s=55,
                    zorder=4,
                )

    ax2.set_yticks(y_base)
    ax2.set_yticklabels(tests)
    ax2.set_xlabel("Median Runtime (s)")
    ax2.set_title(f"Median Runtime Shift: {pre_label} (hollow) vs. {post_label} (filled)")
    ax2.grid(True, axis="x", alpha=0.3)

    period_handles = [
        Line2D([0], [0], color="gray", marker="o", mfc="white", mec="black", ls="None", ms=7, label=pre_label),
        Line2D([0], [0], color="gray", marker="o", mfc="black", mec="black", ls="None", ms=7, label=post_label),
    ]
    ax2.legend(
        handles=period_handles,
        loc="upper left",
        bbox_to_anchor=(1.01, 1.0),
        fontsize="small",
    )

    # --- Panel 3 formatting ---
    ax3.set_title(f"Runtime Variance & Node Contention ({iqr_window}-run Rolling Relative IQR)")
    ax3.set_ylabel("Relative IQR (% of median)")
    ax3.set_xlabel("Commit Date (UTC)")
    ax3.grid(True, alpha=0.3)

    png_path = f"{out_prefix}.png"
    plt.savefig(png_path, dpi=150, bbox_inches="tight")
    print(f"\nSaved plot to {png_path} and raw data to {csv_path}")


def parse_args():
    parser = argparse.ArgumentParser(description="Analyze multi-platform RT runtime competition.")
    parser.add_argument("--repo-dir", default=os.getenv("REPO_DIR", "ufs-weather-model"))
    parser.add_argument("--branch", default=os.getenv("BRANCH", DEFAULT_BRANCH))
    parser.add_argument(
        "--platforms",
        default=os.getenv("PLATFORMS", DEFAULT_PLATFORMS),
        help="Comma-separated list of platforms",
    )
    parser.add_argument(
        "--tests",
        default=os.getenv("TESTS", DEFAULT_TESTS),
        help="Comma-separated list of test names",
    )
    parser.add_argument("--since", default=os.getenv("SINCE_DATE", "2024-11-01"))
    parser.add_argument("--pr-target", default=os.getenv("PR_TARGET", DEFAULT_PR_TARGET))
    parser.add_argument("--iqr-window", type=int, default=int(os.getenv("IQR_WINDOW", "5")))
    parser.add_argument(
        "--show-iqr-band",
        action="store_true",
        help="Overlay shaded rolling Q25-Q75 band on Panel 1",
    )
    parser.add_argument("--out-prefix", default="rt_monitor")
    return parser.parse_args()


def main():
    args = parse_args()
    repo_dir = Path(args.repo_dir)
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    tests = [t.strip() for t in args.tests.split(",") if t.strip()]

    if not tests:
        print("[error] No tests specified. Pass --tests.", file=sys.stderr)
        sys.exit(1)

    ensure_repo(repo_dir, args.branch)
    pr_sha, pr_date = find_pr_commit(repo_dir, args.branch, args.pr_target)
    print(f"PR #{args.pr_target} commit: {pr_sha} ({pr_date})")
    print(f"Platforms ({len(platforms)}): {platforms}")
    print(f"Tests ({len(tests)}): {tests}")

    df = scrape_platform_logs(repo_dir, args.branch, tests, platforms, args.since)
    summarize_and_plot(
        df,
        pr_date,
        args.pr_target,
        out_prefix=args.out_prefix,
        iqr_window=args.iqr_window,
        show_iqr_band=args.show_iqr_band,
    )


if __name__ == "__main__":
    main()
