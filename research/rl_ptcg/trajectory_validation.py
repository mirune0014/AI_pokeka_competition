"""Fail-closed validation for locally generated rule-policy trajectories.

This module is intentionally separate from the Gold/replay tooling.  The IL
entrypoint accepts only manifests emitted by ``collect_trajectories`` and
proves that every action label is the local rule agent's own legal action.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping

from .encoding import SCHEMA
from .collect_trajectories import canonical_tree_sha256
from .trajectory import TrajectoryRecord, raw_action_indices, read_jsonl


RULE_TRAJECTORY_FORMAT = "ptcg-public-rule-trajectory-v3"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _safe_child(root: Path, relative: Any) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError("manifest artifact path must be a non-empty string")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise ValueError("manifest artifact path must be relative: " + relative)
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("manifest artifact escapes dataset directory: " + relative)
    return resolved


def _verify_artifact(root: Path, receipt: Mapping[str, Any]) -> Path:
    path = _safe_child(root, receipt.get("path"))
    if not path.is_file():
        raise FileNotFoundError("manifest artifact missing: " + str(path))
    if path.stat().st_size != receipt.get("bytes"):
        raise ValueError("manifest artifact byte count mismatch: " + str(path))
    if file_sha256(path) != receipt.get("sha256"):
        raise ValueError("manifest artifact SHA256 mismatch: " + str(path))
    return path


def _verify_source_receipt(receipt: Mapping[str, Any], label: str) -> None:
    directory = receipt.get("directory")
    files = receipt.get("files")
    if not isinstance(directory, str) or not isinstance(files, list) or not files:
        raise ValueError(label + " source receipt is incomplete")
    root = Path(directory).resolve()
    canonical_rows = []
    for row in files:
        if not isinstance(row, Mapping):
            raise ValueError(label + " source receipt contains a non-object row")
        path = _safe_child(root, row.get("path"))
        if not path.is_file() or path.stat().st_size != row.get("bytes"):
            raise ValueError(label + " source file missing or changed: " + str(path))
        if file_sha256(path) != row.get("sha256"):
            raise ValueError(label + " source SHA256 mismatch: " + str(path))
        canonical_rows.append(dict(row))
    if canonical_sha256(canonical_rows) != receipt.get("receipt_sha256"):
        raise ValueError(label + " source receipt self-hash mismatch")
    expected_tree = receipt.get("canonical_tree_sha256")
    if label == "engine":
        if not isinstance(expected_tree, str) or canonical_tree_sha256(root) != expected_tree:
            raise ValueError("engine canonical tree SHA256 mismatch")


def _finite(values: list[float], label: str) -> None:
    if any(not math.isfinite(float(value)) for value in values):
        raise ValueError(label + " contains a non-finite value")


def _validate_record(record: TrajectoryRecord, episode: Mapping[str, Any]) -> None:
    if record.schema_version != SCHEMA.version:
        raise ValueError("trajectory encoding schema mismatch")
    if record.episode_id != episode.get("episode_id"):
        raise ValueError("record/episode id mismatch")
    if record.seed != episode.get("seed") or record.seat != episode.get("trainee_seat"):
        raise ValueError("record seed or trainee seat mismatch")
    _finite(record.state_vector, "state_vector")
    _finite([value for row in record.option_vectors for value in row], "option_vectors")
    _finite(record.rule_scores, "rule_scores")
    if record.reward is None or not math.isfinite(float(record.reward)):
        raise ValueError("complete trajectory record requires a finite terminal reward")
    if not math.isfinite(float(record.value_weight)) or float(record.value_weight) <= 0.0:
        raise ValueError("trajectory value_weight must be finite and positive")
    raw_result = episode.get("result")
    expected_result = raw_result if raw_result in (0, 1) else -1
    expected_reward = (
        1.0
        if raw_result == record.seat
        else (-1.0 if raw_result in (0, 1) else 0.0)
    )
    if record.result != expected_result or float(record.reward) != expected_reward:
        raise ValueError("trajectory result/reward does not match the terminal episode")
    if not record.legal_action_mask or not any(record.legal_action_mask):
        raise ValueError("trajectory record has no legal action")
    selected = raw_action_indices(record.selected_action)
    rule = raw_action_indices(record.rule_action)
    if record.policy_target:
        if selected is None or rule is None or not selected:
            raise ValueError("rule-policy label must use raw legal option indices")
        if selected != rule:
            raise ValueError("IL label is not the local rule agent action")
    elif record.selected_action is not None or record.rule_action is not None:
        raise ValueError("value-only opponent row must not contain an action label")


def validate_rule_trajectory_dataset(
    manifest_path: str | Path, *, verify_sources: bool = True
) -> dict[str, Any]:
    """Validate provenance, receipts, paired seeds, masks, and episode closure."""
    path = Path(manifest_path).resolve()
    payload = json.loads(path.read_text(encoding="ascii"))
    if not isinstance(payload, dict) or payload.get("format") != RULE_TRAJECTORY_FORMAT:
        raise ValueError("only local rule-policy trajectory manifests are accepted")
    provenance = payload.get("provenance") or {}
    required_provenance = {
        "label_source": "local_rule_agent",
        "gold_action_labels": False,
        "replay_action_labels": False,
        "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
        "strict_seeded_engine": True,
    }
    if any(provenance.get(key) != value for key, value in required_provenance.items()):
        raise ValueError("trajectory provenance does not permit IL training")

    receipts = payload.get("source_receipts") or {}
    if verify_sources:
        _verify_source_receipt(receipts.get("engine") or {}, "engine")
        _verify_source_receipt(receipts.get("baseline") or {}, "baseline")
        opponents = receipts.get("opponents") or {}
        if set(opponents) != set(payload.get("opponents") or []):
            raise ValueError("opponent source receipts do not match manifest labels")
        for name, receipt in opponents.items():
            _verify_source_receipt(receipt, "opponent " + str(name))

    root = path.parent
    schema = payload.get("schema") or {}
    schema_path = _verify_artifact(root, schema)
    schema_payload = json.loads(schema_path.read_text(encoding="ascii"))
    if schema.get("version") != SCHEMA.version or schema_payload != SCHEMA.to_dict():
        raise ValueError("trajectory schema receipt does not match current encoder")

    episodes = payload.get("episodes")
    if not isinstance(episodes, list) or len(episodes) != payload.get("episode_count"):
        raise ValueError("manifest episode count mismatch")
    by_id: dict[str, Mapping[str, Any]] = {}
    schedule = []
    paired: dict[tuple[str, int], set[int]] = {}
    for episode in episodes:
        if not isinstance(episode, Mapping) or episode.get("status") != "complete":
            raise ValueError("training manifests may contain only complete episodes")
        episode_id = episode.get("episode_id")
        seed = episode.get("seed")
        seat = episode.get("trainee_seat")
        opponent = episode.get("opponent")
        if (
            not isinstance(episode_id, str)
            or episode_id in by_id
            or not isinstance(seed, int)
            or isinstance(seed, bool)
            or seat not in (0, 1)
            or opponent not in (payload.get("opponents") or [])
        ):
            raise ValueError("invalid or duplicate episode identity")
        by_id[episode_id] = episode
        identity = (str(opponent), int(seed))
        paired.setdefault(identity, set()).add(int(seat))
        schedule.append({
            "episode_id": episode_id,
            "opponent": opponent,
            "trainee_seat": seat,
            "seed": seed,
        })
    if any(seats != {0, 1} for seats in paired.values()):
        raise ValueError("every opponent/seed must contain both trainee seats")
    if canonical_sha256(schedule) != payload.get("schedule_sha256"):
        raise ValueError("manifest schedule hash mismatch")

    shard_rows = payload.get("shards")
    if not isinstance(shard_rows, list) or not shard_rows:
        raise ValueError("manifest has no trajectory shards")
    records: list[TrajectoryRecord] = []
    dataset_rows = []
    for receipt in shard_rows:
        if not isinstance(receipt, Mapping):
            raise ValueError("invalid shard receipt")
        shard_path = _verify_artifact(root, receipt)
        shard_records = read_jsonl(shard_path)
        if len(shard_records) != receipt.get("records"):
            raise ValueError("shard record count mismatch: " + str(shard_path))
        records.extend(shard_records)
        dataset_rows.append({
            "path": receipt["path"],
            "bytes": receipt["bytes"],
            "sha256": receipt["sha256"],
        })
    if len(records) != payload.get("record_count") or not records:
        raise ValueError("manifest total record count mismatch or empty dataset")
    expected_dataset_hash = canonical_sha256({
        "schedule_sha256": payload["schedule_sha256"],
        "schema_sha256": schema["sha256"],
        "shards": dataset_rows,
    })
    if expected_dataset_hash != payload.get("dataset_sha256"):
        raise ValueError("trajectory dataset hash mismatch")

    grouped: dict[str, list[TrajectoryRecord]] = {episode_id: [] for episode_id in by_id}
    for record in records:
        episode = by_id.get(record.episode_id)
        if episode is None:
            raise ValueError("record references an undeclared episode")
        _validate_record(record, episode)
        grouped[record.episode_id].append(record)
    for episode_id, episode_records in grouped.items():
        if not episode_records:
            raise ValueError("complete episode has no records: " + episode_id)
        ordered = sorted(episode_records, key=lambda row: row.step)
        if [row.step for row in ordered] != list(range(len(ordered))):
            raise ValueError("episode steps are not unique and contiguous: " + episode_id)
        if [row.terminal for row in ordered] != [False] * (len(ordered) - 1) + [True]:
            raise ValueError("episode terminal marker is not unique and final: " + episode_id)
        if len({row.result for row in ordered}) != 1 or len({row.reward for row in ordered}) != 1:
            raise ValueError("episode result/reward labels are inconsistent: " + episode_id)

    return {
        "format": RULE_TRAJECTORY_FORMAT,
        "manifest": str(path),
        "manifest_sha256": file_sha256(path),
        "dataset_sha256": expected_dataset_hash,
        "episodes": len(episodes),
        "records": len(records),
        "paired_cells": len(paired),
        "schema_version": SCHEMA.version,
        "label_source": "local_rule_agent",
        "opponent_identity_usage": "metadata_only",
        "exact_opponent_deck_usage": "metadata_only",
    }
