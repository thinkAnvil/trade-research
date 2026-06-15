"""
전략 백테스트 결과 시각화.

실행:
    .venv/bin/python -m backtest.visualize            # 전체 run 비교
    .venv/bin/python -m backtest.visualize --run 1    # 특정 run 상세
"""

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.gridspec as gridspec
import matplotlib.pyplot as plt
import pandas as pd

from common import store

DATA_DIR = Path(__file__).parent.parent / "data"
plt.rcParams["font.family"] = "DejaVu Sans"


# ─────────────────────────────────────────────
# 공통 유틸
# ─────────────────────────────────────────────

def equity_curve(pnl_pcts: list[float]) -> list[float]:
    eq = 1.0
    result = [eq]
    for p in pnl_pcts:
        eq *= (1 + p / 100)
        result.append(eq)
    return result


# ─────────────────────────────────────────────
# 1. 전체 run 비교 차트
# ─────────────────────────────────────────────

def plot_overview():
    runs = store.list_runs()
    if runs.empty:
        print("[!] 저장된 run이 없습니다.")
        return

    n = len(runs)
    fig, axes = plt.subplots(1, 3, figsize=(15, 5))
    fig.suptitle("Strategy Comparison", fontsize=14, fontweight="bold")

    labels = [f"#{r.id} {r.name}" for r in runs.itertuples()]

    # 총수익률
    colors = ["#2ecc71" if v >= 0 else "#e74c3c" for v in runs["total_return"]]
    axes[0].bar(labels, runs["total_return"], color=colors)
    axes[0].axhline(0, color="gray", linewidth=0.8)
    axes[0].set_title("Total Return (%)")
    axes[0].set_ylabel("%")
    for ax_tick in axes[0].get_xticklabels():
        ax_tick.set_rotation(15)

    # 승률
    axes[1].bar(labels, runs["win_rate"], color="#3498db")
    axes[1].axhline(50, color="gray", linewidth=0.8, linestyle="--")
    axes[1].set_title("Win Rate (%)")
    axes[1].set_ylim(0, 100)
    for ax_tick in axes[1].get_xticklabels():
        ax_tick.set_rotation(15)

    # MDD
    axes[2].bar(labels, runs["mdd"], color="#e67e22")
    axes[2].set_title("MDD (%)")
    for ax_tick in axes[2].get_xticklabels():
        ax_tick.set_rotation(15)

    plt.tight_layout()
    out = DATA_DIR / "overview.png"
    plt.savefig(out, dpi=130)
    plt.close()
    print(f"[OK] 전체 비교 차트 -> {out}")


# ─────────────────────────────────────────────
# 2. 특정 run 상세 차트
# ─────────────────────────────────────────────

def plot_run(run_id: int):
    runs = store.list_runs()
    row = runs[runs["id"] == run_id]
    if row.empty:
        print(f"[!] run_id={run_id} 없음")
        return

    info = row.iloc[0]
    trades = store.load_trades(run_id)
    if trades.empty:
        print(f"[!] run_id={run_id} 거래 내역 없음")
        return

    pnls = trades["pnl_pct"].tolist()
    eq   = equity_curve(pnls)

    fig = plt.figure(figsize=(14, 9))
    fig.suptitle(
        f"Run #{run_id}  |  {info['name']}  |  {info['market']} {info['unit']}\n"
        f"Params: {info['params']}",
        fontsize=11
    )
    gs = gridspec.GridSpec(2, 2, figure=fig, hspace=0.4, wspace=0.35)

    # ① 자산 곡선
    ax1 = fig.add_subplot(gs[0, :])
    ax1.plot(range(len(eq)), eq, color="#2980b9", linewidth=1.5, label="Equity")
    ax1.axhline(1.0, color="gray", linewidth=0.8, linestyle="--")
    ax1.fill_between(range(len(eq)), eq, 1.0,
                     where=[e >= 1.0 for e in eq], alpha=0.15, color="#2ecc71")
    ax1.fill_between(range(len(eq)), eq, 1.0,
                     where=[e < 1.0 for e in eq],  alpha=0.15, color="#e74c3c")
    ax1.set_title("Equity Curve")
    ax1.set_xlabel("Trade #")
    ax1.set_ylabel("Equity (start=1.0)")
    ax1.legend()

    # ② 거래별 손익 막대
    ax2 = fig.add_subplot(gs[1, 0])
    bar_colors = ["#2ecc71" if p > 0 else "#e74c3c" for p in pnls]
    ax2.bar(range(1, len(pnls) + 1), pnls, color=bar_colors)
    ax2.axhline(0, color="gray", linewidth=0.8)
    ax2.set_title("PnL per Trade (%)")
    ax2.set_xlabel("Trade #")
    ax2.set_ylabel("%")

    # ③ 손익 분포 히스토그램
    ax3 = fig.add_subplot(gs[1, 1])
    ax3.hist(pnls, bins=max(5, len(pnls) // 3), color="#9b59b6", edgecolor="white")
    ax3.axvline(0, color="gray", linewidth=0.8)
    ax3.set_title("PnL Distribution")
    ax3.set_xlabel("%")
    ax3.set_ylabel("Count")

    # 성과 텍스트
    wins  = sum(1 for p in pnls if p > 0)
    avg_w = sum(p for p in pnls if p > 0) / wins if wins else 0
    loss  = len(pnls) - wins
    avg_l = sum(p for p in pnls if p <= 0) / loss if loss else 0
    text = (
        f"Trades : {len(pnls)}\n"
        f"Win    : {wins}  ({info['win_rate']:.1f}%)\n"
        f"Avg W  : {avg_w:+.3f}%\n"
        f"Avg L  : {avg_l:+.3f}%\n"
        f"Return : {info['total_return']:+.2f}%\n"
        f"MDD    : {info['mdd']:.2f}%"
    )
    ax3.text(1.05, 0.97, text, transform=ax3.transAxes,
             fontsize=9, verticalalignment="top",
             bbox=dict(boxstyle="round", facecolor="wheat", alpha=0.5))

    out = DATA_DIR / f"run_{run_id}_{info['name']}.png"
    plt.savefig(out, dpi=130, bbox_inches="tight")
    plt.close()
    print(f"[OK] 상세 차트 -> {out}")


# ─────────────────────────────────────────────
# 3. 여러 run 자산곡선 오버레이
# ─────────────────────────────────────────────

def plot_equity_overlay():
    runs = store.list_runs()
    if runs.empty:
        return

    fig, ax = plt.subplots(figsize=(12, 6))
    ax.set_title("Equity Curve — All Runs", fontsize=13)
    ax.axhline(1.0, color="gray", linewidth=0.8, linestyle="--")

    for r in runs.itertuples():
        trades = store.load_trades(r.id)
        if trades.empty:
            continue
        eq = equity_curve(trades["pnl_pct"].tolist())
        label = f"#{r.id} {r.name} ({r.total_return:+.2f}%)"
        ax.plot(range(len(eq)), eq, label=label, linewidth=1.5)

    ax.set_xlabel("Trade #")
    ax.set_ylabel("Equity (start=1.0)")
    ax.legend()
    ax.grid(alpha=0.3)

    out = DATA_DIR / "equity_overlay.png"
    plt.savefig(out, dpi=130)
    plt.close()
    print(f"[OK] 자산곡선 오버레이 -> {out}")


# ─────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=int, help="특정 run_id 상세 차트")
    args = parser.parse_args()

    if args.run:
        plot_run(args.run)
    else:
        plot_overview()
        plot_equity_overlay()
        # 전체 run 상세도 함께 생성
        runs = store.list_runs()
        for r in runs.itertuples():
            plot_run(r.id)


if __name__ == "__main__":
    main()
