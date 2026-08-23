"""Config-driven, isolated rule-trajectory IL → on-policy RL orchestration."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

from .checkpointing import file_sha256
from .collect_trajectories import (
    agent_receipt,
    canonical_sha256,
    canonical_tree_sha256,
    engine_receipt,
)
from .train_actor_critic import verify_seeded_engine_wrapper
from .trajectory_validation import validate_rule_trajectory_dataset


PIPELINE_SCHEMA = "ptcg-isolated-il-rl-pipeline-v1"
STAGES = ("collect", "il", "rl")
ROOT = Path(__file__).resolve().parents[2]


def _resolve(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + " must be a non-empty path string")
    expanded = Path(os.path.expandvars(value))
    return (expanded if expanded.is_absolute() else ROOT / expanded).resolve()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="ascii", newline="\n") as stream:
            json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _positive_int(value: Any, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(label + " must be a positive integer")
    return value


def _verify_expected_agent_hashes(path: Path, expected: Mapping[str, Any], label: str) -> None:
    for name in ("main.py", "deck.csv"):
        wanted = expected.get(name)
        source = path / name
        if not isinstance(wanted, str) or len(wanted) != 64:
            raise ValueError(label + " must pin SHA256 for " + name)
        if not source.is_file():
            raise FileNotFoundError(label + " source missing: " + str(source))
        actual = file_sha256(source).upper()
        if actual != wanted.upper():
            raise ValueError(
                "%s %s SHA256 mismatch: expected %s, got %s"
                % (label, name, wanted.upper(), actual)
            )


def load_and_preflight_config(
    config_path: str | Path, *, engine_override: str | Path | None = None
) -> dict[str, Any]:
    source_path = Path(config_path).resolve()
    raw = json.loads(source_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != PIPELINE_SCHEMA:
        raise ValueError("pipeline config schema mismatch")
    seed = raw.get("seed")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("pipeline seed must be a non-negative integer")
    safety = raw.get("safety") or {}
    required_safety = {
        "teacher_source": "historical_silver_local_rule_trajectory",
        "gold_action_labels": False,
        "replay_action_labels": False,
        "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
        "device": "cpu",
        "opponent_identity_model_features": False,
        "exact_opponent_deck_model_features": False,
    }
    if any(safety.get(key) != value for key, value in required_safety.items()):
        raise ValueError("pipeline safety contract is missing or unsafe")

    baseline_row = raw.get("baseline") or {}
    baseline = _resolve(baseline_row.get("path"), "baseline.path")
    _verify_expected_agent_hashes(
        baseline, baseline_row.get("expected_sha256") or {}, "historical-silver baseline"
    )
    evaluation_row = raw.get("evaluation_anchor") or {}
    evaluation_anchor = _resolve(evaluation_row.get("path"), "evaluation_anchor.path")
    agent_receipt(evaluation_anchor)
    if evaluation_anchor == baseline:
        raise ValueError("teacher baseline and protected evaluation anchor must use separate paths")

    configured_engine = engine_override if engine_override is not None else raw.get("engine_dir")
    engine = _resolve(str(configured_engine), "engine_dir")
    if not engine.exists():
        raise FileNotFoundError(
            "seeded engine is missing: %s; supply the parent-workspace artifact with --engine-dir"
            % engine
        )
    engine_preflight = verify_seeded_engine_wrapper(engine)
    expected_tree = raw.get("expected_engine_tree_sha256")
    actual_tree = canonical_tree_sha256(engine)
    if not isinstance(expected_tree, str) or actual_tree != expected_tree.upper():
        raise ValueError(
            "seeded engine canonical tree SHA256 mismatch: expected %s, got %s"
            % (expected_tree, actual_tree)
        )

    opponents = []
    seen_names = set()
    for row in raw.get("opponents") or []:
        if not isinstance(row, Mapping):
            raise ValueError("each opponent config must be an object")
        name = row.get("name")
        if not isinstance(name, str) or not name or name in seen_names or "=" in name:
            raise ValueError("opponent names must be unique non-empty labels without '='")
        path = _resolve(row.get("path"), "opponent.path")
        agent_receipt(path)
        opponents.append((name, path))
        seen_names.add(name)
    if not opponents:
        raise ValueError("at least one rule opponent is required")
    if evaluation_anchor in {path for _, path in opponents}:
        raise ValueError("protected evaluation anchor must not be used as a training opponent")

    output_dir = _resolve(raw.get("output_dir"), "output_dir")
    protected_sources = {baseline, evaluation_anchor, engine, *(path for _, path in opponents)}
    if output_dir == ROOT.resolve():
        raise ValueError("pipeline output_dir must not be the repository root")
    if output_dir in protected_sources or any(
        source.is_relative_to(output_dir) or output_dir.is_relative_to(source)
        for source in protected_sources
    ):
        raise ValueError("pipeline output_dir overlaps a protected source directory")

    collection = dict(raw.get("collection") or {})
    games_per_opponent = _positive_int(collection.get("games_per_opponent"), "collection.games_per_opponent")
    if games_per_opponent % 2:
        raise ValueError("collection.games_per_opponent must be even for paired seats")
    _positive_int(collection.get("workers"), "collection.workers")
    _positive_int(collection.get("max_steps"), "collection.max_steps")
    il = dict(raw.get("il") or {})
    for key in ("epochs", "batch_size", "min_epochs", "patience"):
        _positive_int(il.get(key), "il." + key)
    for key in ("learning_rate", "weight_decay", "value_weight", "policy_weight"):
        if not isinstance(il.get(key), (int, float)) or float(il[key]) <= 0.0:
            raise ValueError("il." + key + " must be positive")
    validation_fraction = il.get("validation_fraction")
    if not isinstance(validation_fraction, (int, float)) or not 0.0 < float(validation_fraction) < 1.0:
        raise ValueError("il.validation_fraction must be between zero and one")
    if il.get("validation_group") not in ("episode", "seed", "deck"):
        raise ValueError("il.validation_group must be episode, seed, or deck")
    rl = dict(raw.get("rl") or {})
    for key in ("epochs", "games_per_epoch", "max_steps"):
        _positive_int(rl.get(key), "rl." + key)
    if int(rl["games_per_epoch"]) % (2 * len(opponents)):
        raise ValueError("rl.games_per_epoch must cover both seats for every opponent")
    for key in ("learning_rate", "weight_decay", "value_coefficient", "max_grad_norm"):
        if not isinstance(rl.get(key), (int, float)) or float(rl[key]) <= 0.0:
            raise ValueError("rl." + key + " must be positive")
    if not isinstance(rl.get("entropy_coefficient"), (int, float)) or float(rl["entropy_coefficient"]) < 0.0:
        raise ValueError("rl.entropy_coefficient must be non-negative")

    resolved = {
        "schema_version": PIPELINE_SCHEMA,
        "config_path": str(source_path),
        "seed": seed,
        "output_dir": output_dir,
        "engine_dir": engine,
        "baseline": baseline,
        "evaluation_anchor": evaluation_anchor,
        "opponents": opponents,
        "collection": collection,
        "il": il,
        "rl": rl,
        "safety": required_safety,
        "expected_engine_tree_sha256": expected_tree.upper(),
        "preflight": {
            "engine": engine_preflight,
            "engine_tree_sha256": actual_tree,
            "baseline": agent_receipt(baseline),
            "evaluation_anchor": agent_receipt(evaluation_anchor),
            "opponents": {
                name: agent_receipt(path) for name, path in opponents
            },
        },
    }
    digest_value = {
        key: value
        for key, value in resolved.items()
        if key not in ("preflight", "config_path")
    }
    digest_value["output_dir"] = str(output_dir)
    digest_value["engine_dir"] = str(engine)
    digest_value["baseline"] = str(baseline)
    digest_value["evaluation_anchor"] = str(evaluation_anchor)
    digest_value["opponents"] = [(name, str(path)) for name, path in opponents]
    digest_value["source_binding"] = {
        "engine_tree_sha256": actual_tree,
        "baseline": resolved["preflight"]["baseline"]["receipt_sha256"],
        "evaluation_anchor": resolved["preflight"]["evaluation_anchor"]["receipt_sha256"],
        "opponents": {
            name: receipt["receipt_sha256"]
            for name, receipt in resolved["preflight"]["opponents"].items()
        },
    }
    resolved["resolved_config_sha256"] = canonical_sha256(digest_value)
    return resolved


def build_commands(config: Mapping[str, Any]) -> dict[str, list[str]]:
    output = Path(config["output_dir"])
    trajectories = output / "trajectories"
    il_output = output / "il"
    rl_output = output / "rl"
    opponents = [
        token
        for name, path in config["opponents"]
        for token in ("--opponent", "%s=%s" % (name, path))
    ]
    collection = config["collection"]
    il = config["il"]
    rl = config["rl"]
    return {
        "collect": [
            sys.executable, "-B", "-m", "research.rl_ptcg.collect_trajectories",
            "--engine-dir", str(config["engine_dir"]),
            "--baseline", str(config["baseline"]),
            *opponents,
            "--games-per-opponent", str(collection["games_per_opponent"]),
            "--workers", str(collection["workers"]),
            "--seed", str(config["seed"]),
            "--max-steps", str(collection["max_steps"]),
            "--output-dir", str(trajectories),
        ],
        "il": [
            sys.executable, "-B", "-m", "research.rl_ptcg.train_policy_value",
            "--data", str(trajectories),
            "--data-manifest", str(trajectories / "manifest.json"),
            "--output-dir", str(il_output),
            "--epochs", str(il["epochs"]),
            "--batch-size", str(il["batch_size"]),
            "--learning-rate", str(il["learning_rate"]),
            "--weight-decay", str(il["weight_decay"]),
            "--value-weight", str(il["value_weight"]),
            "--policy-weight", str(il["policy_weight"]),
            "--validation-fraction", str(il["validation_fraction"]),
            "--validation-group", str(il["validation_group"]),
            "--seed", str(config["seed"]),
            "--device", "cpu",
            "--patience", str(il["patience"]),
            "--min-epochs", str(il["min_epochs"]),
            "--ignore-opponent-deck",
            "--ignore-opponent-features",
        ],
        "rl": [
            sys.executable, "-B", "-m", "research.rl_ptcg.train_actor_critic",
            "--input-checkpoint", str(il_output / "best.pt"),
            "--engine-dir", str(config["engine_dir"]),
            "--baseline", str(config["baseline"]),
            *opponents,
            "--output-dir", str(rl_output),
            "--epochs", str(rl["epochs"]),
            "--games-per-epoch", str(rl["games_per_epoch"]),
            "--seed", str(config["seed"]),
            "--learning-rate", str(rl["learning_rate"]),
            "--weight-decay", str(rl["weight_decay"]),
            "--value-coefficient", str(rl["value_coefficient"]),
            "--entropy-coefficient", str(rl["entropy_coefficient"]),
            "--max-grad-norm", str(rl["max_grad_norm"]),
            "--max-steps", str(rl["max_steps"]),
            "--device", "cpu",
        ],
    }


def _latest_checkpoint(directory: Path) -> Path | None:
    values = sorted(directory.glob("checkpoint_*.pt")) if directory.is_dir() else []
    return values[-1] if values else None


def _run(command: Sequence[str]) -> None:
    completed = subprocess.run(list(command), cwd=ROOT, check=False)
    if completed.returncode != 0:
        raise RuntimeError("pipeline subprocess exited with code %d" % completed.returncode)


def run_pipeline(
    config: Mapping[str, Any], *, resume: bool, until_stage: str = "rl"
) -> dict[str, Any]:
    output = Path(config["output_dir"])
    state_path = output / "pipeline_state.json"
    if resume:
        if not state_path.is_file():
            raise FileNotFoundError("--resume requires pipeline_state.json")
        state = json.loads(state_path.read_text(encoding="ascii"))
        if state.get("resolved_config_sha256") != config["resolved_config_sha256"]:
            raise ValueError("resume config/source contract differs from pipeline state")
    else:
        if output.exists() and any(output.iterdir()):
            raise FileExistsError("pipeline output_dir is not empty; use --resume")
        output.mkdir(parents=True, exist_ok=True)
        state = {
            "schema_version": PIPELINE_SCHEMA,
            "resolved_config_sha256": config["resolved_config_sha256"],
            "config_path": config["config_path"],
            "stages": {stage: {"status": "pending"} for stage in STAGES},
        }
        _atomic_json(state_path, state)
    commands = build_commands(config)
    stop_index = STAGES.index(until_stage)
    for stage in STAGES[: stop_index + 1]:
        row = state["stages"][stage]
        if row.get("status") == "complete":
            artifact = Path(str(row.get("artifact", "")))
            if not artifact.is_file() or file_sha256(artifact) != row.get("artifact_sha256"):
                raise ValueError("completed stage artifact is missing or changed: " + stage)
            if stage == "collect":
                validate_rule_trajectory_dataset(artifact)
            continue
        if stage == "collect":
            manifest = output / "trajectories" / "manifest.json"
            if manifest.is_file():
                receipt = validate_rule_trajectory_dataset(manifest)
                row.update({
                    "status": "complete",
                    "artifact": str(manifest),
                    "artifact_sha256": file_sha256(manifest),
                    "receipt": receipt,
                })
                _atomic_json(state_path, state)
                continue
            trajectory_dir = output / "trajectories"
            if trajectory_dir.exists() and any(trajectory_dir.iterdir()):
                raise ValueError(
                    "partial trajectory collection cannot be resumed safely; choose a new output_dir"
                )
        command = list(commands[stage])
        if stage == "il":
            latest = _latest_checkpoint(output / "il")
            if latest is not None:
                command.extend(("--resume-checkpoint", str(latest)))
        elif stage == "rl":
            latest = _latest_checkpoint(output / "rl")
            if latest is not None:
                command.extend(("--resume-checkpoint", str(latest)))
        row.update({"status": "running", "command": command})
        _atomic_json(state_path, state)
        _run(command)
        if stage == "collect":
            receipt = validate_rule_trajectory_dataset(output / "trajectories" / "manifest.json")
            artifact = output / "trajectories" / "manifest.json"
        elif stage == "il":
            artifact = output / "il" / "best.pt"
            if not artifact.is_file():
                raise FileNotFoundError("IL stage did not publish best.pt")
            receipt = {"checkpoint_sha256": file_sha256(artifact)}
        else:
            artifact = output / "rl" / "latest.pt"
            if not artifact.is_file():
                raise FileNotFoundError("RL stage did not publish latest.pt")
            receipt = {"checkpoint_sha256": file_sha256(artifact)}
        row.update({
            "status": "complete",
            "artifact": str(artifact),
            "artifact_sha256": file_sha256(artifact),
            "receipt": receipt,
        })
        _atomic_json(state_path, state)
    return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--engine-dir", type=Path,
        help="Override engine_dir with an ignored seeded-engine artifact from another workspace.",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--until-stage", choices=STAGES, default="rl")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.dry_run and args.resume:
            raise ValueError("--dry-run and --resume cannot be combined")
        config = load_and_preflight_config(args.config, engine_override=args.engine_dir)
        commands = build_commands(config)
        if args.dry_run:
            report = {
                "schema_version": PIPELINE_SCHEMA,
                "dry_run": True,
                "resolved_config_sha256": config["resolved_config_sha256"],
                "preflight": config["preflight"],
                "safety": config["safety"],
                "commands": commands,
                "writes_started": False,
                "training_started": False,
            }
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        state = run_pipeline(config, resume=args.resume, until_stage=args.until_stage)
        print(json.dumps(state, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({
            "stage": "preflight_or_pipeline",
            "status": "failed",
            "error_type": type(error).__name__,
            "error": str(error),
        }, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
