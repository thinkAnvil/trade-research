#!/usr/bin/env python3
"""Run one actual G5 managed AVG-RSI -> Scalping DryRun replacement."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.position_snapshot_client import PositionSnapshotClient, PositionState
from common.signal_contract import hmac_signature
from common.signal_outbox import OutboxStatus, SignalOutbox
from trade_research.runtime.coordination import managed_outbox_path


UTC = timezone.utc
SERVICE_ID = "trade-research"
TIMEFRAME = "minutes/1"
TIMESTAMP_HEADER = "X-TradeCore-Timestamp"
SIGNATURE_HEADER = "X-TradeCore-Signature"


class GateFailure(RuntimeError):
    pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--market", required=True)
    parser.add_argument("--signal-url", required=True)
    parser.add_argument("--slug", required=True)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--secret-env", default="TRADECORE_SIGNAL_SECRET")
    args = parser.parse_args()
    try:
        run_gate(args)
    except Exception as exc:
        try:
            _record_blocked_release_artifact(args, exc)
        except Exception as artifact_exc:
            print(
                f"G5 BLOCKED artifact error: {type(artifact_exc).__name__}: {artifact_exc}",
                file=sys.stderr,
            )
        print(f"G5 BLOCKED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"G5 PASS artifact={args.artifact_dir.resolve()}")
    return 0


def run_gate(args) -> None:
    artifact = args.artifact_dir.resolve()
    artifact.mkdir(parents=True, exist_ok=False)
    secret = os.environ.get(args.secret_env)
    if secret is None or not secret or secret != secret.strip():
        raise GateFailure(f"{args.secret_env} must be explicitly supplied")
    if os.environ.get("UPBIT_ACCESS_KEY") or os.environ.get("UPBIT_SECRET_KEY"):
        raise GateFailure("Upbit secrets must be absent from the G5 Research process")

    pid_path = ROOT / f".pid-{args.slug}"
    ready_path = ROOT / f".ready-{args.slug}.json"
    if pid_path.exists() or ready_path.exists():
        raise GateFailure("G5 slug already has a PID or ready record")

    now = datetime.now(UTC)
    first_boundary = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    stop_boundary = first_boundary + timedelta(minutes=1)
    scalping_boundary = stop_boundary + timedelta(minutes=1)
    fixture_path = artifact / "g5-candles.json"
    fixture_digest = _write_exact_json(
        fixture_path,
        _build_fixture(args.market, first_boundary, stop_boundary, scalping_boundary),
    )
    active_path = artifact / "runtime-active.yaml"
    candidate_path = artifact / "runtime-candidate.yaml"
    runtime_root = artifact / "runtime-state"
    status_dir = artifact / "status"
    _write_runtime_config(
        active_path,
        profile=args.profile,
        market=args.market,
        signal_url=args.signal_url,
        secret_env=args.secret_env,
        strategy="avg_rsi",
        candle_count=62,
        strategy_config=ROOT / "strategy_plugins" / "avg_rsi" / "config.yaml",
        fixture_path=fixture_path,
        fixture_digest=fixture_digest,
        runtime_root=runtime_root,
        status_dir=status_dir,
    )
    _write_runtime_config(
        candidate_path,
        profile=args.profile,
        market=args.market,
        signal_url=args.signal_url,
        secret_env=args.secret_env,
        strategy="scalping",
        candle_count=500,
        strategy_config=ROOT / "strategy_plugins" / "scalping" / "config.yaml",
        fixture_path=fixture_path,
        fixture_digest=fixture_digest,
        runtime_root=runtime_root,
        status_dir=status_dir,
    )

    events_path = artifact / "phase-events.jsonl"
    source_before = _source_inventory()
    prior_delivery_ids = _acknowledged_delivery_ids(args.profile, args.market)
    _event(events_path, "DATA", "READY", {
        "fixtureSha256": fixture_digest,
        "market": args.market,
        "timeframe": TIMEFRAME,
        "firstClosedCandleAt": _iso(first_boundary),
        "stopClosedCandleAt": _iso(stop_boundary),
        "scalpingClosedCandleAt": _iso(scalping_boundary),
        "upbitHttpRequests": 0,
    })

    position_client = PositionSnapshotClient(
        url=args.signal_url.replace("/api/signals", "/api/position-snapshots/query"),
        profile=args.profile,
        mode="DRY_RUN",
        service_id=SERVICE_ID,
        secret=secret,
    )
    initial = position_client.query(market=args.market)
    _assert_position(initial, PositionState.FLAT)
    _event(events_path, "RECONCILIATION", "INITIAL_FLAT", _position_payload(initial))

    environment = os.environ.copy()
    environment["TRADE_RESEARCH_SKIP_DOTENV"] = "true"
    environment["TRADE_RESEARCH_RUNTIME_CONFIG"] = str(active_path)
    environment["TRADECORE_EXECUTION_MODE"] = "DRY_RUN"
    environment.pop("TRADE_RESEARCH_CANDIDATE_CONFIG", None)

    log_path = ROOT / "logs" / f"runtime_{args.market.replace('-', '_')}.log"
    avg_offset = log_path.stat().st_size if log_path.exists() else 0
    _sleep_until(first_boundary + timedelta(seconds=1, milliseconds=200))
    avg_started = False
    scalping_started = False
    try:
        avg_start = _run_wrapper("start-managed.sh", args, environment)
        (artifact / "avg-start.txt").write_text(avg_start.stdout + avg_start.stderr, encoding="utf-8")
        if avg_start.returncode != 0:
            raise GateFailure("AVG-RSI managed start failed")
        avg_started = True
        avg_ready = _read_json(ready_path)
        avg_pid = _pid_from_record(pid_path)
        _event(events_path, "PROCESS", "AVG_RSI_STARTED", {
            "pid": avg_pid,
            "strategy": avg_ready["strategy"],
            "configDigest": avg_ready["config_digest"],
            "runtimeConfigDigest": avg_ready["runtime_config_digest"],
        })

        concurrent = _run_wrapper("start-managed.sh", args, environment)
        (artifact / "concurrent-start.txt").write_text(
            concurrent.stdout + concurrent.stderr,
            encoding="utf-8",
        )
        if concurrent.returncode == 0:
            raise GateFailure("a concurrent managed sender was unexpectedly admitted")
        _event(events_path, "CONCURRENCY", "BLOCKED", {
            "attemptExitCode": concurrent.returncode,
            "admittedConcurrentSenders": 0,
        })

        opened = _wait_position(
            position_client,
            args.market,
            PositionState.OPEN,
            deadline=first_boundary + timedelta(seconds=45),
            pid_path=pid_path,
        )
        _event(events_path, "RECONCILIATION", "OPEN", _position_payload(opened))
        flattened = _wait_position(
            position_client,
            args.market,
            PositionState.FLAT,
            deadline=stop_boundary + timedelta(seconds=45),
            pid_path=pid_path,
        )
        _event(events_path, "RECONCILIATION", "FLAT", _position_payload(flattened))

        outbox_evidence = _collect_outbox(
            args.profile,
            args.market,
            events_path,
            exclude_delivery_ids=prior_delivery_ids,
        )
        if [item["action"] for item in outbox_evidence] != ["BUY", "SELL"]:
            raise GateFailure("actual acknowledged delivery sequence is not BUY then SELL")

        replay_evidence = _replay_sell_delivery(
            profile=args.profile,
            market=args.market,
            signal_url=args.signal_url,
            secret=secret,
            first_delivery=outbox_evidence[-1],
            position_client=position_client,
            events_path=events_path,
        )

        avg_stop = _run_wrapper("stop-managed.sh", args, environment)
        (artifact / "avg-stop.txt").write_text(avg_stop.stdout + avg_stop.stderr, encoding="utf-8")
        if avg_stop.returncode != 0 or pid_path.exists() or ready_path.exists():
            raise GateFailure("AVG-RSI exact process exit was not proven")
        avg_started = False
        _copy_log_slice(log_path, avg_offset, artifact / "avg-runner.log")
        _event(events_path, "PROCESS", "AVG_RSI_EXITED", {"pid": avg_pid, "alive": False})

        _sleep_until(scalping_boundary + timedelta(seconds=1, milliseconds=200))
        scalping_offset = log_path.stat().st_size if log_path.exists() else 0
        environment["TRADE_RESEARCH_CANDIDATE_CONFIG"] = str(candidate_path)
        scalping_start = _run_wrapper("start-managed.sh", args, environment)
        (artifact / "scalping-start.txt").write_text(
            scalping_start.stdout + scalping_start.stderr,
            encoding="utf-8",
        )
        if scalping_start.returncode != 0:
            raise GateFailure("Scalping activate-and-run failed")
        scalping_started = True
        scalping_ready = _read_json(ready_path)
        scalping_pid = _pid_from_record(pid_path)
        if scalping_ready.get("strategy") != "scalping":
            raise GateFailure("ready record does not identify Scalping")
        if active_path.read_bytes() != candidate_path.read_bytes():
            raise GateFailure("active runtime config is not the exact candidate bytes")
        status = _wait_scalping_hold(status_dir, scalping_pid, scalping_boundary)
        _event(events_path, "ACTIVATION", "SCALPING_READY", {
            "pid": scalping_pid,
            "strategy": scalping_ready["strategy"],
            "configDigest": scalping_ready["config_digest"],
            "runtimeConfigDigest": scalping_ready["runtime_config_digest"],
            "lastDecisionAction": status["last_decision_action"],
            "lastDeliveryOutcome": status["last_delivery_outcome"],
        })

        final_position = position_client.query(market=args.market)
        _assert_position(final_position, PositionState.FLAT)
        final_outbox = _collect_outbox(
            args.profile,
            args.market,
            None,
            exclude_delivery_ids=prior_delivery_ids,
        )
        if len(final_outbox) != 2:
            raise GateFailure("Scalping restart created an unexpected Core delivery")
        _event(events_path, "RECONCILIATION", "FINAL_FLAT", _position_payload(final_position))

        scalping_stop = _run_wrapper("stop-managed.sh", args, environment)
        (artifact / "scalping-stop.txt").write_text(
            scalping_stop.stdout + scalping_stop.stderr,
            encoding="utf-8",
        )
        if scalping_stop.returncode != 0 or pid_path.exists() or ready_path.exists():
            raise GateFailure("Scalping exact process exit was not proven")
        scalping_started = False
        _copy_log_slice(log_path, scalping_offset, artifact / "scalping-runner.log")
        _event(events_path, "PROCESS", "SCALPING_EXITED", {"pid": scalping_pid, "alive": False})
    finally:
        if avg_started or scalping_started or pid_path.exists():
            _run_wrapper("stop-managed.sh", args, environment)

    source_after = _source_inventory()
    if source_after != source_before:
        raise GateFailure("production source changed during the measured strategy replacement")
    coordination = managed_outbox_path(args.profile, args.market, "DRY_RUN").parent
    if coordination.exists():
        shutil.copytree(coordination, artifact / "coordination", dirs_exist_ok=True)
    summary = {
        "schemaVersion": 1,
        "result": "PASS",
        "profile": args.profile,
        "market": args.market,
        "executionMode": "DRY_RUN",
        "fixtureSha256": fixture_digest,
        "deliveries": outbox_evidence,
        "finalPosition": _position_payload(final_position),
        "sellReplay": replay_evidence,
        "replayNewDryRunFills": 0,
        "historicalAcknowledgedDeliveriesPreserved": len(prior_delivery_ids),
        "commonCodeChangesDuringSwitch": 0,
        "concurrentSendersAdmitted": 0,
        "upbitHttpRequests": 0,
        "upbitSecretsRequired": 0,
        "exchangeOrders": 0,
        "dryRunOrders": 2,
        "sourceInventorySha256": _mapping_digest(source_after),
    }
    _write_exact_json(artifact / "summary.json", summary)


def _build_fixture(market: str, first, stop, scalping) -> dict[str, object]:
    avg_spec = _read_json(ROOT / "tests" / "fixtures" / "decisions" / "avg_rsi_golden.json")["generator"]
    scalping_spec = _read_json(
        ROOT / "tests" / "fixtures" / "decisions" / "scalping_golden.json"
    )["generators"]["sell"]
    first_candles = _generated_candles(avg_spec, first)
    previous_close = float(first_candles[-1]["close"])
    stop_close = previous_close * 0.90
    stop_candles = first_candles[1:] + [{
        "openedAt": _iso(stop - timedelta(minutes=1)),
        "closedAt": _iso(stop),
        "open": previous_close,
        "high": previous_close + 1.0,
        "low": stop_close - 1.0,
        "close": stop_close,
        "volume": 100.0,
    }]
    scalping_candles = _generated_candles(scalping_spec, scalping)
    return {
        "schemaVersion": 1,
        "market": market,
        "source": "g5-release-fixture",
        "snapshots": [
            _snapshot(first, first_candles),
            _snapshot(stop, stop_candles),
            _snapshot(scalping, scalping_candles),
        ],
    }


def _generated_candles(spec: dict[str, Any], boundary: datetime) -> list[dict[str, object]]:
    count = int(spec["count"])
    start = boundary - timedelta(minutes=count)
    candles = []
    for index in range(count):
        close = (
            float(spec["base"])
            + float(spec["drift"]) * index
            + float(spec["amplitude"])
            * math.sin(float(spec["frequency"]) * index + float(spec["phase"]))
        )
        volume = float(spec["volume"])
        if spec.get("volume_mode") == "last_low" and index >= count - 3:
            volume = 20.0
        if spec.get("volume_mode") == "last_high" and index >= count - 3:
            volume = 300.0
        opened = start + timedelta(minutes=index)
        wick = float(spec["wick"])
        candles.append({
            "openedAt": _iso(opened),
            "closedAt": _iso(opened + timedelta(minutes=1)),
            "open": close,
            "high": close + wick,
            "low": close - wick,
            "close": close,
            "volume": volume,
        })
    return candles


def _snapshot(boundary: datetime, candles: list[dict[str, object]]) -> dict[str, object]:
    return {
        "availableAt": _iso(boundary),
        "timeframe": TIMEFRAME,
        "candles": candles,
    }


def _write_runtime_config(path: Path, **values) -> None:
    payload = {
        "schemaVersion": 1,
        "profile": values["profile"],
        "market": values["market"],
        "executionMode": "DRY_RUN",
        "launchIntent": "core-dryrun",
        "activeStrategy": values["strategy"],
        "timeframe": TIMEFRAME,
        "candleCount": values["candle_count"],
        "intervalSeconds": 1,
        "evaluationPosition": "UNKNOWN",
        "catalogRoot": str(ROOT / "strategy_plugins"),
        "strategyConfig": str(values["strategy_config"]),
        "runtimeStateRoot": str(values["runtime_root"]),
        "statusDir": str(values["status_dir"]),
        "coreDryRun": {
            "signalUrl": values["signal_url"],
            "serviceId": SERVICE_ID,
            "signalSecretEnv": values["secret_env"],
            "positionMaxAgeSeconds": 15,
            "signalExpiresAfterSeconds": 45,
        },
        "releaseFixture": {
            "path": str(values["fixture_path"]),
            "sha256": values["fixture_digest"],
        },
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _run_wrapper(name: str, args, environment) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(ROOT / "scripts" / name),
            args.profile,
            args.market,
            args.slug,
            f"G5 {args.market}",
        ],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=45,
    )


def _wait_position(client, market, expected, *, deadline, pid_path):
    while datetime.now(UTC) < deadline:
        if pid_path.exists():
            _assert_pid_alive(pid_path)
        snapshot = client.query(market=market)
        if snapshot.position_state is expected:
            _assert_position(snapshot, expected)
            return snapshot
        time.sleep(0.5)
    raise GateFailure(f"position did not become {expected.value} before deadline")


def _assert_position(snapshot, expected) -> None:
    if snapshot.position_state is not expected:
        raise GateFailure(f"expected {expected.value}, got {snapshot.position_state.value}")
    if snapshot.has_open_orders is not False:
        raise GateFailure("Core position snapshot reports an open order")
    if snapshot.source != "DRY_RUN_VIRTUAL_LEDGER":
        raise GateFailure("position source is not the DryRun virtual ledger")
    if expected is PositionState.FLAT and snapshot.total_volume != 0:
        raise GateFailure("FLAT position contains non-zero volume")
    if expected is PositionState.OPEN and snapshot.total_volume <= 0:
        raise GateFailure("OPEN position has no positive volume")


def _position_payload(snapshot) -> dict[str, object]:
    return {
        "profile": snapshot.profile,
        "market": snapshot.market,
        "mode": snapshot.mode,
        "positionState": snapshot.position_state.value,
        "totalVolume": str(snapshot.total_volume),
        "hasOpenOrders": snapshot.has_open_orders,
        "source": snapshot.source,
        "asOf": _iso(snapshot.as_of),
    }


def _acknowledged_delivery_ids(profile: str, market: str) -> frozenset[str]:
    path = managed_outbox_path(profile, market, "DRY_RUN")
    if not path.exists():
        return frozenset()
    store = SignalOutbox(path)
    return frozenset(
        entry.delivery_id
        for entry in store.list_by_status(OutboxStatus.ACKNOWLEDGED)
    )


def _collect_outbox(
    profile: str,
    market: str,
    events_path: Path | None,
    *,
    exclude_delivery_ids: frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    path = managed_outbox_path(profile, market, "DRY_RUN")
    store = SignalOutbox(path)
    if store.list_pending():
        raise GateFailure("scoped durable outbox still has pending deliveries")
    entries = [
        entry
        for entry in sorted(
            store.list_by_status(OutboxStatus.ACKNOWLEDGED),
            key=lambda item: item.decision_at,
        )
        if entry.delivery_id not in exclude_delivery_ids
    ]
    evidence = []
    for entry in entries:
        payload = json.loads(entry.body)
        receipt = _stored_receipt_response(entry.receipt_body)
        item = {
            "strategyId": payload["strategyId"],
            "strategyVersion": payload["strategyVersion"],
            "configDigest": payload["configDigest"],
            "decisionId": entry.decision_id,
            "deliveryId": entry.delivery_id,
            "action": entry.action,
            "closedCandleAt": payload["closedCandleAt"],
            "reasonCode": payload["reasonCode"],
            "requestBodySha256": entry.body_sha256,
            "receiptCode": entry.receipt_code,
            "orderId": receipt.get("orderId"),
            "orderStatus": receipt.get("status"),
            "dryRun": receipt.get("dryRun"),
        }
        if item["receiptCode"] != "order_executed" or item["orderStatus"] != "FILLED":
            raise GateFailure("acknowledged delivery is not an actual filled DryRun order")
        if item["dryRun"] is not True or not item["orderId"]:
            raise GateFailure("delivery receipt lacks DryRun order evidence")
        evidence.append(item)
        if events_path is not None:
            _event(events_path, "DECISION", "RECORDED", {
                key: item[key] for key in (
                    "strategyId", "strategyVersion", "configDigest", "decisionId",
                    "action", "closedCandleAt", "reasonCode",
                )
            })
            _event(events_path, "DELIVERY", "CONFIRMED_FILLED", item)
    return evidence


def _replay_sell_delivery(
    *,
    profile: str,
    market: str,
    signal_url: str,
    secret: str,
    first_delivery: dict[str, object],
    position_client: PositionSnapshotClient,
    events_path: Path,
) -> dict[str, object]:
    """Replay the exact acknowledged SELL body and prove no second fill was created."""

    store = SignalOutbox(managed_outbox_path(profile, market, "DRY_RUN"))
    delivery_id = first_delivery.get("deliveryId")
    if not isinstance(delivery_id, str) or not delivery_id:
        raise GateFailure("first SELL evidence has no deliveryId")
    matches = [
        entry
        for entry in store.list_by_status(OutboxStatus.ACKNOWLEDGED)
        if entry.delivery_id == delivery_id
    ]
    if len(matches) != 1:
        raise GateFailure("exact acknowledged SELL body is unavailable for replay")
    sell = matches[0]
    if sell.action != "SELL":
        raise GateFailure("replay delivery is not SELL")
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: hmac_signature(secret, timestamp, sell.body),
    }
    try:
        response = requests.post(
            signal_url,
            data=sell.body,
            headers=headers,
            timeout=10,
        )
    except requests.exceptions.RequestException as exc:
        raise GateFailure("exact SELL replay request failed") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise GateFailure("exact SELL replay response is not JSON") from exc

    _assert_replay_response(
        http_status=response.status_code,
        payload=payload,
        expected_order_id=first_delivery.get("orderId"),
        expected_body_sha256=sell.body_sha256,
    )
    after = position_client.query(market=market)
    _assert_position(after, PositionState.FLAT)
    evidence = {
        "deliveryId": sell.delivery_id,
        "requestBodySha256": sell.body_sha256,
        "httpStatus": response.status_code,
        "replayed": True,
        "orderId": payload["orderId"],
        "orderStatus": payload["status"],
        "newDryRunFills": 0,
        "evidenceBasis": "stored replay, same orderId, final authoritative FLAT",
        "positionAfterReplay": _position_payload(after),
    }
    _event(events_path, "REPLAY", "NO_NEW_FILL", evidence)
    return evidence


def _assert_replay_response(
    *,
    http_status: int,
    payload: object,
    expected_order_id: object,
    expected_body_sha256: str,
) -> None:
    if http_status != 200 or not isinstance(payload, dict):
        raise GateFailure("exact SELL replay was not a successful Core response")
    if payload.get("replayed") is not True:
        raise GateFailure("Core did not identify the exact SELL retry as replayed")
    if payload.get("code") != "order_executed" or payload.get("status") != "FILLED":
        raise GateFailure("exact SELL replay did not return the stored filled result")
    if payload.get("dryRun") is not True:
        raise GateFailure("exact SELL replay is not DryRun evidence")
    if not expected_order_id or payload.get("orderId") != expected_order_id:
        raise GateFailure("exact SELL replay returned a different orderId")
    if payload.get("requestBodySha256") != expected_body_sha256:
        raise GateFailure("exact SELL replay returned a different body digest")


def _record_blocked_release_artifact(args, failure: Exception) -> None:
    """Record the recognized 5,500 KRW OPEN/DUST safety outcome without marking PASS."""

    artifact = args.artifact_dir.resolve()
    summary_path = artifact / "summary.json"
    events_path = artifact / "phase-events.jsonl"
    if not artifact.exists() or summary_path.exists() or not events_path.exists():
        return

    events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    data_event = next(
        (event for event in events if event.get("phase") == "DATA"),
        None,
    )
    if data_event is None:
        return
    data_evidence = data_event.get("evidence", {})
    expected_candles = {
        data_evidence.get("firstClosedCandleAt"),
        data_evidence.get("stopClosedCandleAt"),
    }
    expected_candles.discard(None)
    if len(expected_candles) != 2:
        return

    store = SignalOutbox(managed_outbox_path(args.profile, args.market, "DRY_RUN"))
    all_entries = store.list_by_status(OutboxStatus.ACKNOWLEDGED)
    entries = sorted(
        (
            entry
            for entry in all_entries
            if json.loads(entry.body).get("closedCandleAt") in expected_candles
        ),
        key=lambda entry: entry.decision_at,
    )
    if [entry.action for entry in entries] != ["BUY", "SELL"]:
        return
    deliveries = [_delivery_evidence(entry) for entry in entries]
    buy, sell = deliveries
    if buy["receiptCode"] != "order_executed" or buy["orderStatus"] != "FILLED":
        return
    if sell["receiptCode"] != "rejected_min_notional" or sell["orderId"] is not None:
        return

    secret = os.environ.get(args.secret_env)
    if secret is None or not secret or secret != secret.strip():
        raise GateFailure(f"{args.secret_env} must be supplied for blocked replay evidence")
    position_client = PositionSnapshotClient(
        url=args.signal_url.replace("/api/signals", "/api/position-snapshots/query"),
        profile=args.profile,
        mode="DRY_RUN",
        service_id=SERVICE_ID,
        secret=secret,
    )
    position = position_client.query(market=args.market)
    _assert_position(position, PositionState.OPEN)
    replay = _replay_rejected_min_notional(
        signal_url=args.signal_url,
        secret=secret,
        sell=entries[-1],
        market=args.market,
        position_client=position_client,
    )
    _event(events_path, "REPLAY", "NO_NEW_FILL", replay)
    _event(events_path, "RELEASE", "BLOCKED_MIN_NOTIONAL", {
        "requiredFinalPosition": "FLAT",
        "actualFinalPosition": "OPEN",
        "reason": str(failure),
    })
    summary = {
        "schemaVersion": 1,
        "result": "BLOCKED",
        "profile": args.profile,
        "market": args.market,
        "executionMode": "DRY_RUN",
        "reasonCode": "rejected_min_notional",
        "reason": str(failure),
        "minOrderNotionalKrw": "5500",
        "deliveries": deliveries,
        "finalPosition": _position_payload(position),
        "requiredFinalPosition": "FLAT",
        "sellReplay": replay,
        "replayNewDryRunFills": 0,
        "historicalAcknowledgedDeliveriesPreserved": len(all_entries) - len(entries),
        "exchangeOrders": 0,
        "dryRunOrders": 1,
        "releaseCriteriaMet": False,
    }
    _write_exact_json(summary_path, summary)


def _delivery_evidence(entry) -> dict[str, object]:
    payload = json.loads(entry.body)
    receipt = _stored_receipt_response(entry.receipt_body)
    return {
        "strategyId": payload["strategyId"],
        "strategyVersion": payload["strategyVersion"],
        "configDigest": payload["configDigest"],
        "decisionId": entry.decision_id,
        "deliveryId": entry.delivery_id,
        "action": entry.action,
        "closedCandleAt": payload["closedCandleAt"],
        "reasonCode": payload["reasonCode"],
        "requestBodySha256": entry.body_sha256,
        "receiptCode": entry.receipt_code,
        "executed": receipt.get("executed"),
        "orderId": receipt.get("orderId"),
        "orderStatus": receipt.get("status"),
        "dryRun": receipt.get("dryRun"),
        "reason": receipt.get("reason"),
    }


def _replay_rejected_min_notional(
    *,
    signal_url: str,
    secret: str,
    sell,
    market: str,
    position_client: PositionSnapshotClient,
) -> dict[str, object]:
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: hmac_signature(secret, timestamp, sell.body),
    }
    try:
        response = requests.post(
            signal_url,
            data=sell.body,
            headers=headers,
            timeout=10,
        )
    except requests.exceptions.RequestException as exc:
        raise GateFailure("minimum-notional SELL replay request failed") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise GateFailure("minimum-notional SELL replay response is not JSON") from exc
    _assert_rejected_min_notional_replay(
        http_status=response.status_code,
        payload=payload,
        expected_body_sha256=sell.body_sha256,
    )
    after = position_client.query(market=market)
    _assert_position(after, PositionState.OPEN)
    return {
        "deliveryId": sell.delivery_id,
        "requestBodySha256": sell.body_sha256,
        "httpStatus": response.status_code,
        "replayed": True,
        "code": "rejected_min_notional",
        "newOrders": 0,
        "newDryRunFills": 0,
        "positionAfterReplay": _position_payload(after),
    }


def _assert_rejected_min_notional_replay(
    *,
    http_status: int,
    payload: object,
    expected_body_sha256: str,
) -> None:
    if http_status != 200 or not isinstance(payload, dict):
        raise GateFailure("minimum-notional SELL replay was not successful")
    if payload.get("replayed") is not True or payload.get("code") != "rejected_min_notional":
        raise GateFailure("minimum-notional SELL retry is not the stored rejection replay")
    if payload.get("executed") is not False or payload.get("submittedNow") is not False:
        raise GateFailure("minimum-notional SELL replay reports new execution work")
    if any(payload.get(field) is not None for field in ("orderId", "side", "status", "dryRun")):
        raise GateFailure("minimum-notional SELL replay contains an order")
    if payload.get("requestBodySha256") != expected_body_sha256:
        raise GateFailure("minimum-notional SELL replay returned a different body digest")


def _stored_receipt_response(value: bytes | None) -> dict[str, object]:
    if value is None:
        raise GateFailure("acknowledged delivery has no stored receipt")
    try:
        envelope = json.loads(value)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateFailure("stored receipt is not valid JSON") from exc
    if not isinstance(envelope, dict) or set(envelope) != {"httpStatus", "response"}:
        raise GateFailure("stored receipt envelope has an unexpected shape")
    response = envelope["response"]
    if envelope["httpStatus"] != 200 or not isinstance(response, dict):
        raise GateFailure("stored receipt is not a successful Core response")
    return response


def _wait_scalping_hold(status_dir: Path, pid: int, boundary: datetime) -> dict[str, object]:
    deadline = boundary + timedelta(seconds=40)
    while datetime.now(UTC) < deadline:
        paths = tuple(status_dir.glob("strategy_status_*.json"))
        if len(paths) == 1:
            status = _read_json(paths[0])
            if (
                status.get("pid") == pid
                and status.get("strategy") == "scalping"
                and status.get("last_decision_action") == "HOLD"
                and str(status.get("last_delivery_outcome", "")).startswith("NOT_SENT")
            ):
                return status
        time.sleep(0.25)
    raise GateFailure("Scalping did not reach a no-send HOLD cycle")


def _pid_from_record(path: Path) -> int:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, value = line.split("=", 1)
        values[key] = value
    pid = int(values["pid"])
    _assert_pid_alive(path)
    return pid


def _assert_pid_alive(path: Path) -> None:
    pid = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("pid="):
            pid = int(line.split("=", 1)[1])
    if pid is None:
        raise GateFailure("managed PID record has no pid")
    try:
        os.kill(pid, 0)
    except OSError as exc:
        raise GateFailure("managed process exited before the gate completed") from exc


def _source_inventory() -> dict[str, str]:
    roots = (
        ROOT / "common",
        ROOT / "strategy_api",
        ROOT / "strategy_catalog",
        ROOT / "strategy_plugins",
        ROOT / "trade_research",
        ROOT / "scripts",
    )
    result = {}
    for base in roots:
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {".py", ".sh", ".yaml"}:
                continue
            result[path.relative_to(ROOT).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _mapping_digest(value: dict[str, str]) -> str:
    exact = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(exact).hexdigest()


def _event(path: Path, phase: str, result: str, evidence: dict[str, object]) -> None:
    payload = {
        "schemaVersion": 1,
        "recordedAt": _iso(datetime.now(UTC)),
        "phase": phase,
        "result": result,
        "evidence": evidence,
    }
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _write_exact_json(path: Path, value: object) -> str:
    exact = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    path.write_bytes(exact)
    return "sha256:" + hashlib.sha256(exact).hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise GateFailure(f"expected JSON object: {path}")
    return value


def _copy_log_slice(source: Path, offset: int, target: Path) -> None:
    if not source.exists():
        raise GateFailure("managed runner log was not created")
    with source.open("rb") as stream:
        stream.seek(offset)
        target.write_bytes(stream.read())


def _sleep_until(value: datetime) -> None:
    while True:
        remaining = (value - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 1.0))


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


if __name__ == "__main__":
    raise SystemExit(main())
