"""Application service behind ``trade-research backtest``."""

from __future__ import annotations

from pathlib import Path

from strategy_api.v1 import StrategyContractError
from strategy_catalog import LaunchIntent, StrategyCatalogError, StrategyRegistry

from .artifacts import (
    ArtifactBundle,
    ArtifactWriteError,
    write_official_artifacts,
)
from .candle_csv import CandleDataError, load_candle_csv
from .official_config import BacktestConfigError, OfficialBacktestConfig
from .plugin_runner import PluginBacktestRunner


PROJECT_ROOT = Path(__file__).resolve().parent.parent
OFFICIAL_CATALOG_ROOT = PROJECT_ROOT / "strategy_plugins"


class OfficialBacktestError(ValueError):
    """Stable command-level failure suitable for CLI reporting."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def run_official_backtest(
    *,
    config_path: Path,
    artifact_directory: Path,
    catalog_root: Path = OFFICIAL_CATALOG_ROOT,
) -> ArtifactBundle:
    try:
        if artifact_directory.resolve().exists():
            raise ArtifactWriteError(
                "ARTIFACT_EXISTS",
                "artifact directory already exists; refusing to overwrite it",
            )
        config = OfficialBacktestConfig.load(config_path)
        data = load_candle_csv(config.data, timeframe=config.timeframe)
        if len(data.candles) < config.candle_window:
            raise CandleDataError(
                "INSUFFICIENT_DATA",
                "candle data has fewer rows than candle_window",
            )

        registry = StrategyRegistry.from_trusted_root(
            catalog_root,
            config_overrides={
                config.strategy.strategy_id: config.strategy.config_path,
            },
            active_strategy_id=config.strategy.strategy_id,
            intent=LaunchIntent.EVALUATE_ONLY,
        )
        registered = registry.get(config.strategy.strategy_id)
        if registered.manifest.strategy_version != config.strategy.strategy_version:
            raise BacktestConfigError(
                "VERSION_MISMATCH",
                "strategy.strategy_version does not match the official manifest",
            )
        if registered.config.config_digest != config.strategy.config_revision:
            raise BacktestConfigError(
                "STRATEGY_CONFIG_REVISION_MISMATCH",
                "strategy behavior config does not match strategy.config_revision",
            )
        if (
            registered.manifest.state_schema_version
            != config.strategy.initial_state.schema_version
        ):
            raise BacktestConfigError(
                "VERSION_MISMATCH",
                "initial state schema does not match the official strategy manifest",
            )

        result = PluginBacktestRunner(
            registered=registered,
            market=config.market,
            timeframe=config.timeframe,
            candle_window=config.candle_window,
            assumptions=config.assumptions,
            initial_state=config.strategy.initial_state,
        ).run(data.candles)
        return write_official_artifacts(
            artifact_directory=artifact_directory,
            config=config,
            data=data,
            registered=registered,
            result=result,
        )
    except OfficialBacktestError:
        raise
    except (
        ArtifactWriteError,
        BacktestConfigError,
        CandleDataError,
    ) as exc:
        raise OfficialBacktestError(exc.code, exc.message) from exc
    except StrategyCatalogError as exc:
        raise OfficialBacktestError(exc.code.value, exc.message) from exc
    except StrategyContractError as exc:
        raise OfficialBacktestError(exc.code.value, exc.message) from exc
    except (OSError, TypeError, ValueError) as exc:
        raise OfficialBacktestError(
            "BACKTEST_EXECUTION_FAILED",
            str(exc),
        ) from exc
