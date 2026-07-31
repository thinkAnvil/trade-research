"""Deterministic, all-or-nothing artifact writer for official backtests."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path

from strategy_catalog import RegisteredStrategy

from .candle_csv import LoadedCandleData
from .official_config import (
    GAP_POLICY,
    SIZING_POLICY,
    SLIPPAGE_POLICY,
    OfficialBacktestConfig,
)
from .plugin_runner import PluginBacktestResult


SUMMARY_FILE = "summary.json"
FILLS_FILE = "fills.csv"
TRADES_FILE = "trades.csv"
EXECUTION_EVENTS_FILE = "execution_events.csv"
EQUITY_FILE = "equity.csv"
EQUITY_PNG_FILE = "equity.png"
RUN_MANIFEST_FILE = "run_manifest.json"


class ArtifactWriteError(ValueError):
    """Artifact destination or atomic publication failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ArtifactBundle:
    directory: Path
    result_digest: str
    input_digest: str
    run_status: str


def write_official_artifacts(
    *,
    artifact_directory: Path,
    config: OfficialBacktestConfig,
    data: LoadedCandleData,
    registered: RegisteredStrategy,
    result: PluginBacktestResult,
) -> ArtifactBundle:
    if not isinstance(artifact_directory, Path):
        raise ArtifactWriteError(
            "ARTIFACT_PATH_INVALID",
            "artifact directory must be pathlib.Path",
        )
    target = artifact_directory.resolve()
    if target.exists():
        raise ArtifactWriteError(
            "ARTIFACT_EXISTS",
            "artifact directory already exists; refusing to overwrite it",
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(
            tempfile.mkdtemp(
                prefix=f".{target.name}.tmp-",
                dir=target.parent,
            )
        )
    except OSError as exc:
        raise ArtifactWriteError(
            "ARTIFACT_PATH_UNWRITABLE",
            "artifact parent directory cannot be prepared",
        ) from exc

    try:
        _write_json(temporary / SUMMARY_FILE, _summary(config, data, result))
        _write_fills(temporary / FILLS_FILE, result)
        _write_trades(temporary / TRADES_FILE, result)
        _write_execution_events(temporary / EXECUTION_EVENTS_FILE, result)
        _write_equity(temporary / EQUITY_FILE, result)
        _write_equity_png(temporary / EQUITY_PNG_FILE, config, result)

        row_counts = {
            FILLS_FILE: len(result.fills),
            TRADES_FILE: len(result.trades),
            EXECUTION_EVENTS_FILE: len(result.execution_events),
            EQUITY_FILE: len(result.equity_curve),
        }
        payload_files = {}
        for name in (
            SUMMARY_FILE,
            FILLS_FILE,
            TRADES_FILE,
            EXECUTION_EVENTS_FILE,
            EQUITY_FILE,
            EQUITY_PNG_FILE,
        ):
            path = temporary / name
            payload_files[name] = {
                "revision": _file_revision(path),
                "size_bytes": path.stat().st_size,
                "row_count": row_counts.get(name),
            }
        _write_json(
            temporary / RUN_MANIFEST_FILE,
            _artifact_manifest(
                config=config,
                data=data,
                registered=registered,
                result=result,
                payload_files=payload_files,
            ),
        )
        os.rename(temporary, target)
    except ArtifactWriteError:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    except (OSError, TypeError, ValueError) as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        raise ArtifactWriteError(
            "ARTIFACT_WRITE_FAILED",
            "artifact directory could not be published atomically",
        ) from exc

    return ArtifactBundle(
        directory=target,
        result_digest=result.result_digest,
        input_digest=str(result.run_manifest["input_digest"]),
        run_status=result.run_status.value,
    )


def _summary(
    config: OfficialBacktestConfig,
    data: LoadedCandleData,
    result: PluginBacktestResult,
) -> dict[str, object]:
    benchmark = _json_ready(result.benchmark)
    if not isinstance(benchmark, dict):
        raise TypeError("benchmark serialization must produce a mapping")
    benchmark.pop("equity_curve")
    return {
        "schema_version": 1,
        "run_status": result.run_status.value,
        "halted_reason_code": result.halted_reason_code,
        "result_digest": result.result_digest,
        "input_digest": result.run_manifest["input_digest"],
        "market": config.market,
        "timeframe": config.timeframe,
        "data_revision": data.source_revision,
        "strategy_id": config.strategy.strategy_id,
        "strategy_version": config.strategy.strategy_version,
        "metrics": _json_ready(result.metrics),
        "benchmark": benchmark,
        "final_portfolio": _json_ready(result.final_portfolio),
        "final_position": result.final_position.value,
        "pending_decision": _json_ready(result.pending_decision),
    }


def _artifact_manifest(
    *,
    config: OfficialBacktestConfig,
    data: LoadedCandleData,
    registered: RegisteredStrategy,
    result: PluginBacktestResult,
    payload_files: Mapping[str, object],
) -> dict[str, object]:
    runner_manifest = result.run_manifest
    return {
        "schema_version": config.artifact_schema_version,
        "result_digest": result.result_digest,
        "backtest_config": {
            "schema_version": config.schema_version,
            "source_revision": config.source_revision,
            "effective_config_revision": config.effective_config_revision,
            "snapshot": config.effective_config,
        },
        "data_source": {
            "format": config.data.format,
            "configured_path": config.data.configured_path,
            "configured_revision": config.data.revision,
            "source_revision": data.source_revision,
            "normalized_revision": runner_manifest["data"]["revision"],
            "size_bytes": data.byte_count,
            "row_count": data.row_count,
            "timestamp_semantics": "NAIVE_ASIA_SEOUL_CANDLE_OPEN",
            "gap_policy": GAP_POLICY,
        },
        "strategy": {
            "strategy_id": registered.manifest.strategy_id,
            "strategy_version": registered.manifest.strategy_version,
            "strategy_source_revision": runner_manifest["strategy_source_digest"],
            "behavior_config_path": config.strategy.configured_config_path,
            "behavior_config_revision": registered.config.config_digest,
            "behavior_config": _json_ready(registered.config.values),
            "initial_state": _json_ready(config.strategy.initial_state),
            "initial_state_revision": runner_manifest[
                "initial_strategy_state_digest"
            ],
        },
        "execution_contract": {
            "sizing_policy": SIZING_POLICY,
            "slippage_policy": SLIPPAGE_POLICY,
            **runner_manifest["execution_assumptions"],
        },
        "performance_model": runner_manifest["performance_model"],
        "runner_manifest": runner_manifest,
        "run_result": {
            "run_status": result.run_status.value,
            "halted_reason_code": result.halted_reason_code,
            "input_digest": runner_manifest["input_digest"],
            "model_digest": runner_manifest["model_digest"],
            "result_digest": result.result_digest,
            "evaluation_count": len(result.evaluations),
            "execution_event_count": len(result.execution_events),
            "fill_count": len(result.fills),
            "trade_count": len(result.trades),
            "equity_point_count": len(result.equity_curve),
            "final_position": result.final_position.value,
            "pending_decision": _json_ready(result.pending_decision),
        },
        "payload_files": payload_files,
        "inventory_note": "run_manifest.json is excluded from its own payload hash inventory",
    }


def _write_fills(path: Path, result: PluginBacktestResult) -> None:
    headers = (
        "action",
        "decision_candle_closed_at",
        "filled_at",
        "fill_price_krw",
        "requested_quantity",
        "quantity",
        "gross_amount_krw",
        "fee_rate",
        "fee_amount_krw",
        "cash_delta_krw",
        "asset_delta",
        "cash_before_krw",
        "asset_before",
        "cash_after_krw",
        "asset_after",
        "cumulative_fee_after_krw",
        "strategy_state_committed",
        "committed_strategy_state_digest",
    )
    rows = (
        (
            fill.action.value,
            fill.decision_candle_closed_at.isoformat(),
            fill.filled_at.isoformat(),
            str(fill.fill_price_krw),
            str(fill.requested_quantity),
            str(fill.quantity),
            str(fill.gross_amount_krw),
            str(fill.fee_rate),
            str(fill.fee_amount_krw),
            str(fill.cash_delta_krw),
            str(fill.asset_delta),
            str(fill.portfolio_before.cash_balance_krw),
            str(fill.portfolio_before.asset_quantity),
            str(fill.portfolio_after.cash_balance_krw),
            str(fill.portfolio_after.asset_quantity),
            str(fill.portfolio_after.cumulative_fee_krw),
            str(fill.strategy_state_committed).lower(),
            fill.committed_strategy_state_digest or "",
        )
        for fill in result.fills
    )
    _write_csv(path, headers, rows)


def _write_trades(path: Path, result: PluginBacktestResult) -> None:
    headers = tuple(field.name for field in fields(result.trades[0])) if result.trades else (
        "opened_at",
        "closed_at",
        "acquired_quantity",
        "sold_quantity",
        "acquisition_gross_amount_krw",
        "acquisition_fee_krw",
        "acquisition_cost_krw",
        "sale_gross_amount_krw",
        "sale_fee_krw",
        "net_sale_proceeds_krw",
        "net_pnl_krw",
        "net_return",
    )
    rows = (
        tuple(_csv_value(getattr(trade, header)) for header in headers)
        for trade in result.trades
    )
    _write_csv(path, headers, rows)


def _write_execution_events(path: Path, result: PluginBacktestResult) -> None:
    headers = (
        "outcome",
        "action",
        "decision_candle_closed_at",
        "occurred_at",
        "reason_code",
        "strategy_state_committed",
        "executed_quantity",
    )
    rows = (
        (
            event.outcome.value,
            event.action.value,
            event.decision_candle_closed_at.isoformat(),
            event.occurred_at.isoformat(),
            event.reason_code,
            str(event.strategy_state_committed).lower(),
            str(event.executed_quantity),
        )
        for event in result.execution_events
    )
    _write_csv(path, headers, rows)


def _write_equity(path: Path, result: PluginBacktestResult) -> None:
    headers = (
        "candle_opened_at",
        "candle_closed_at",
        "gross_mark_price_krw",
        "estimated_sell_fill_price_krw",
        "cash_balance_krw",
        "asset_quantity",
        "cumulative_fee_krw",
        "gross_equity_krw",
        "liquidation_gross_amount_krw",
        "liquidation_fee_krw",
        "liquidation_equity_krw",
        "peak_equity_krw",
        "drawdown",
        "mdd",
        "position",
        "benchmark_gross_equity_krw",
        "benchmark_liquidation_equity_krw",
        "benchmark_drawdown",
        "benchmark_mdd",
    )
    if len(result.equity_curve) != len(result.benchmark.equity_curve):
        raise ArtifactWriteError(
            "EQUITY_RECONCILIATION_FAILED",
            "strategy and benchmark equity curves have different lengths",
        )
    rows = []
    for point, benchmark in zip(
        result.equity_curve,
        result.benchmark.equity_curve,
        strict=True,
    ):
        rows.append(
            (
                point.candle_opened_at.isoformat(),
                point.candle_closed_at.isoformat(),
                str(point.gross_mark_price_krw),
                str(point.estimated_sell_fill_price_krw),
                str(point.cash_balance_krw),
                str(point.asset_quantity),
                str(point.cumulative_fee_krw),
                str(point.gross_equity_krw),
                str(point.liquidation_gross_amount_krw),
                str(point.liquidation_fee_krw),
                str(point.liquidation_equity_krw),
                str(point.peak_equity_krw),
                str(point.drawdown),
                str(point.mdd),
                point.position.value,
                str(benchmark.gross_equity_krw),
                str(benchmark.liquidation_equity_krw),
                str(benchmark.drawdown),
                str(benchmark.mdd),
            )
        )
    _write_csv(path, headers, rows)


def _write_equity_png(
    path: Path,
    config: OfficialBacktestConfig,
    result: PluginBacktestResult,
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    indexes = list(range(len(result.equity_curve)))
    strategy_values = [
        float(point.liquidation_equity_krw) for point in result.equity_curve
    ]
    benchmark_values = [
        float(point.liquidation_equity_krw)
        for point in result.benchmark.equity_curve
    ]
    with plt.rc_context(
        {
            "font.family": "DejaVu Sans",
            "font.size": 9,
            "axes.grid": True,
            "grid.alpha": 0.25,
            "axes.formatter.use_locale": False,
        }
    ):
        figure, axis = plt.subplots(figsize=(10, 5), dpi=120)
        axis.plot(indexes, strategy_values, label=config.strategy.strategy_id, linewidth=1.6)
        axis.plot(
            indexes,
            benchmark_values,
            label="buy-and-hold benchmark",
            linewidth=1.2,
            alpha=0.8,
        )
        axis.set_title(
            f"{config.market} {config.timeframe} liquidation equity"
        )
        axis.set_xlabel("completed candle")
        axis.set_ylabel("KRW")
        axis.legend()
        ticks = _tick_indexes(len(indexes))
        labels = [
            result.equity_curve[index].candle_closed_at.isoformat()
            for index in ticks
        ]
        axis.set_xticks(ticks, labels, rotation=20, ha="right")
        figure.tight_layout()
        figure.savefig(
            path,
            format="png",
            dpi=120,
            metadata={"Software": "trade-research artifact-v1"},
        )
        plt.close(figure)


def _tick_indexes(count: int) -> list[int]:
    if count <= 1:
        return [0]
    tick_count = min(6, count)
    return sorted(
        {
            round(index * (count - 1) / (tick_count - 1))
            for index in range(tick_count)
        }
    )


def _write_csv(path: Path, headers: tuple[str, ...], rows) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(headers)
        writer.writerows(rows)


def _write_json(path: Path, value: object) -> None:
    ready = _json_ready(value)
    path.write_text(
        json.dumps(
            ready,
            allow_nan=False,
            ensure_ascii=True,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _json_ready(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("artifact output cannot contain NaN or Infinity")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("artifact output cannot contain non-finite Decimal")
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return value.as_posix()
    if is_dataclass(value):
        return {
            field.name: _json_ready(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("artifact mappings must have string keys")
        return {key: _json_ready(value[key]) for key in sorted(value)}
    if isinstance(value, (tuple, list)):
        return [_json_ready(item) for item in value]
    raise TypeError(f"unsupported artifact value: {type(value).__name__}")


def _csv_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _file_revision(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
