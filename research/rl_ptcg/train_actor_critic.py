"""CPU-only on-policy actor-critic fine-tuning from a verified IL checkpoint.

The teacher/reference agent is always a local rule agent.  Kaggle Gold and
public replay actions are deliberately outside this module's input surface.
"""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import sys
from typing import Any, Mapping, Sequence

import torch

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "infrastructure" / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ptcg_common import ensure_engine_on_path, load_agent, pushd, read_deck

from .checkpointing import (
    atomic_torch_save,
    capture_rng_state,
    file_sha256,
    restore_rng_state,
    seed_cpu,
)
from .collect_trajectories import agent_receipt, engine_receipt, parse_opponent
from .encoding import SCHEMA
from .policy_value import ModelConfig, PolicyValueNet
from .train_policy_value import collate
from .trajectory import make_record, raw_action_indices


RL_CHECKPOINT_SCHEMA = "ptcg-policy-value-actor-critic-v1"


def verify_seeded_engine_wrapper(engine_dir: str | Path) -> dict[str, Any]:
    """Statically prove the configured wrapper exposes a required seed arg."""
    root = Path(engine_dir).resolve()
    game_path = root / "cg" / "game.py"
    if not game_path.is_file():
        raise FileNotFoundError("seeded engine wrapper missing: " + str(game_path))
    tree = ast.parse(game_path.read_text(encoding="utf-8"), filename=str(game_path))
    function = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "battle_start"
        ),
        None,
    )
    if function is None:
        raise ValueError("seeded engine wrapper has no battle_start function")
    parameters = [argument.arg for argument in (*function.args.posonlyargs, *function.args.args)]
    parameters.extend(argument.arg for argument in function.args.kwonlyargs)
    if "seed" not in parameters:
        raise ValueError("engine battle_start does not expose a seed parameter")
    receipt = engine_receipt(root)
    return {
        "directory": str(root),
        "game_py_sha256": file_sha256(game_path),
        "runtime_receipt_sha256": receipt["receipt_sha256"],
    }


def _seed_module(agent: Any, seed: int) -> None:
    module_random = getattr(getattr(agent, "module", None), "random", None)
    if hasattr(module_random, "seed"):
        module_random.seed(seed)


def _rule_scores(agent: Any, observation: dict[str, Any]) -> list[float]:
    module = getattr(agent, "module", None)
    convert = getattr(module, "to_observation_class", None)
    score_option = getattr(module, "score_option", None)
    if not callable(convert) or not callable(score_option):
        raise AttributeError("rule anchor requires to_observation_class and score_option")
    with pushd(agent.agent_dir):
        converted = convert(observation)
        options = list(getattr(getattr(converted, "select", None), "option", []) or [])
        raw_options = list((observation.get("select") or {}).get("option") or [])
        if len(options) != len(raw_options):
            raise ValueError("rule anchor converted a different number of legal options")
        scores = []
        for option in options:
            value = score_option(converted, option)
            score = float(value[0] if isinstance(value, tuple) else value)
            if not math.isfinite(score):
                raise ValueError("rule anchor returned a non-finite option score")
            scores.append(score)
    return scores


def paired_schedule(
    opponents: Sequence[tuple[str, Path]], game_id: int, seed: int
) -> tuple[tuple[str, Path], int, int]:
    if not opponents:
        raise ValueError("at least one opponent is required")
    pair_id = int(game_id) // 2
    return opponents[pair_id % len(opponents)], int(game_id) % 2, int(seed) + pair_id


def sample_masked_without_replacement(
    logits: torch.Tensor,
    mask: torch.Tensor,
    count: int,
    generator: torch.Generator,
) -> tuple[list[int], torch.Tensor, torch.Tensor]:
    """Sample a legal ordered action and retain differentiable log-probability."""
    if logits.ndim != 1 or mask.shape != logits.shape or mask.dtype != torch.bool:
        raise ValueError("logits and boolean action mask must be one-dimensional and aligned")
    if count < 1 or count > int(mask.sum()):
        raise ValueError("selection count exceeds the legal action mask")
    remaining = mask.clone()
    selected: list[int] = []
    log_probabilities = []
    entropies = []
    for _ in range(count):
        masked = logits.masked_fill(~remaining, torch.finfo(logits.dtype).min)
        log_probs = torch.log_softmax(masked, dim=0)
        sampling_probabilities = torch.softmax(masked.detach(), dim=0)
        index = int(torch.multinomial(sampling_probabilities, 1, generator=generator).item())
        if not bool(remaining[index]):
            raise RuntimeError("masked sampler selected an illegal action")
        selected.append(index)
        log_probabilities.append(log_probs[index])
        entropy_probabilities = torch.softmax(masked, dim=0)
        safe_log_probs = log_probs.masked_fill(~remaining, 0.0)
        entropies.append(-(entropy_probabilities * safe_log_probs).sum())
        remaining[index] = False
    return selected, torch.stack(log_probabilities).sum(), torch.stack(entropies).mean()


def _checkpoint_model(payload: Mapping[str, Any], device: torch.device) -> PolicyValueNet:
    if payload.get("schema") != SCHEMA.to_dict():
        raise ValueError("policy checkpoint encoding schema mismatch")
    config = ModelConfig.from_dict(dict(payload["model_config"]))
    if (
        tuple(config.state_feature_names) != tuple(SCHEMA.state_feature_names)
        or tuple(config.option_feature_names) != tuple(SCHEMA.option_feature_names)
    ):
        raise ValueError("policy checkpoint feature names do not match current schema")
    model = PolicyValueNet(config).to(device)
    model.load_state_dict(payload["model_state"], strict=True)
    return model


def validate_il_handoff(path: str | Path, device: torch.device) -> tuple[dict, PolicyValueNet]:
    checkpoint_path = Path(path).resolve()
    payload = torch.load(checkpoint_path, map_location=device, weights_only=False)
    training = payload.get("training") or {}
    manifest = training.get("data_manifest") or {}
    if (
        training.get("algorithm") != "rule_policy_behavior_cloning_and_terminal_value"
        or manifest.get("label_source") != "local_rule_agent"
        or training.get("gold_action_labels") is not False
        or training.get("replay_action_labels") is not False
        or training.get("opponent_identity_model_features") is not False
        or training.get("exact_opponent_deck_model_features") is not False
    ):
        raise ValueError("RL handoff requires a verified local rule-policy IL checkpoint")
    return payload, _checkpoint_model(payload, device)


def terminal_reward(observation: Mapping[str, Any], trainee_seat: int) -> float:
    result = ((observation or {}).get("current") or {}).get("result")
    if result == trainee_seat:
        return 1.0
    if result in (0, 1):
        return -1.0
    if result == 2:
        return 0.0
    raise ValueError("episode did not reach a terminal result")


def play_episode(
    args: argparse.Namespace,
    model: PolicyValueNet,
    opponent: tuple[str, Path],
    game_id: int,
    trainee_seat: int,
    engine_seed: int,
    policy_generator: torch.Generator,
) -> tuple[float, dict[str, torch.Tensor], dict[str, Any]]:
    from cg.game import battle_finish, battle_select, battle_start

    opponent_name, opponent_dir = opponent
    baseline_dir = args.baseline.resolve()
    opponent_dir = opponent_dir.resolve()
    trainee = load_agent(baseline_dir, "ilrl_rule_anchor_%08d" % game_id)
    adversary = load_agent(opponent_dir, "ilrl_opponent_%08d" % game_id)
    _seed_module(trainee, engine_seed)
    _seed_module(adversary, engine_seed)
    random.seed(engine_seed)
    trainee_deck = read_deck(baseline_dir / "deck.csv")
    opponent_deck = read_deck(opponent_dir / "deck.csv")
    decks = (
        (trainee_deck, opponent_deck)
        if trainee_seat == 0
        else (opponent_deck, trainee_deck)
    )
    observation, start_data = battle_start(*decks, seed=engine_seed)
    if not observation:
        raise RuntimeError("seeded battle_start failed: " + str(getattr(start_data, "errorType", "unknown")))
    log_probabilities: list[torch.Tensor] = []
    entropies: list[torch.Tensor] = []
    values: list[torch.Tensor] = []
    fallback_decisions = 0
    final_observation = observation
    model.eval()  # deterministic dropout-free rollout; gradients remain enabled.
    try:
        for _step in range(args.max_steps):
            current = observation.get("current") or {}
            options = list((observation.get("select") or {}).get("option") or [])
            if current.get("result") not in (None, -1):
                break
            if not options:
                raise RuntimeError("engine stopped before a terminal result")
            player = int(current.get("yourIndex", 0))
            if player != trainee_seat:
                action = adversary(observation)
            else:
                # Calling the exact rule anchor first preserves its stateful
                # bookkeeping and establishes the legal selection cardinality.
                rule_action = trainee(observation)
                indices = raw_action_indices(rule_action)
                if indices is None or not indices:
                    action = rule_action
                    fallback_decisions += 1
                else:
                    scores = _rule_scores(trainee, observation)
                    record = make_record(
                        observation,
                        episode_id="rl-%08d" % game_id,
                        step=len(values),
                        rule_scores=scores,
                        rule_action=rule_action,
                        selected_action=rule_action,
                        matchup=opponent_name,
                        opponent=opponent_name,
                        seed=engine_seed,
                        legal_action_mask=[True] * len(options),
                    )
                    batch = collate([record], use_opponent_features=False)
                    logits, value = model(
                        batch["state"],
                        batch["options"],
                        batch["mask"],
                        batch["rule_features"],
                        batch["matchup_ids"],
                        None,  # Never expose a known full opponent deck to the policy.
                    )
                    selected, log_probability, entropy = sample_masked_without_replacement(
                        logits[0], batch["mask"][0], len(indices), policy_generator
                    )
                    action = selected
                    log_probabilities.append(log_probability)
                    entropies.append(entropy)
                    values.append(value[0])
            observation = battle_select(action)
            if not observation:
                raise RuntimeError("engine rejected an action during RL rollout")
            final_observation = observation
        else:
            raise RuntimeError("RL rollout reached max_steps without a terminal result")
    finally:
        battle_finish()
    reward = terminal_reward(final_observation, trainee_seat)
    tensors = {
        "log_probabilities": (
            torch.stack(log_probabilities) if log_probabilities else torch.empty(0)
        ),
        "entropies": torch.stack(entropies) if entropies else torch.empty(0),
        "values": torch.stack(values) if values else torch.empty(0),
    }
    return reward, tensors, {
        "opponent": opponent_name,
        "seat": trainee_seat,
        "seed": engine_seed,
        "reward": reward,
        "decisions": len(values),
        "fallback_decisions": fallback_decisions,
        "result": ((final_observation or {}).get("current") or {}).get("result"),
    }


def update_episode(
    model: PolicyValueNet,
    optimizer: torch.optim.Optimizer,
    tensors: Mapping[str, torch.Tensor],
    reward: float,
    *,
    value_coefficient: float,
    entropy_coefficient: float,
    max_grad_norm: float,
) -> dict[str, float] | None:
    values = tensors["values"]
    if values.numel() == 0:
        return None
    log_probabilities = tensors["log_probabilities"]
    entropies = tensors["entropies"]
    returns = torch.full_like(values, float(reward))
    advantages = returns - values.detach()
    policy_loss = -(log_probabilities * advantages).mean()
    value_loss = torch.nn.functional.smooth_l1_loss(values, returns)
    entropy = entropies.mean()
    loss = policy_loss + value_coefficient * value_loss - entropy_coefficient * entropy
    optimizer.zero_grad(set_to_none=True)
    loss.backward()
    gradient_norm = torch.nn.utils.clip_grad_norm_(model.parameters(), max_grad_norm)
    optimizer.step()
    return {
        "loss": float(loss.detach()),
        "policy_loss": float(policy_loss.detach()),
        "value_loss": float(value_loss.detach()),
        "entropy": float(entropy.detach()),
        "gradient_norm": float(gradient_norm.detach()),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-checkpoint", type=Path, required=True)
    parser.add_argument("--resume-checkpoint", type=Path)
    parser.add_argument("--engine-dir", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--opponent", action="append", type=parse_opponent, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--epochs", type=int, required=True)
    parser.add_argument("--games-per-epoch", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--learning-rate", type=float, default=1e-5)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--value-coefficient", type=float, default=0.5)
    parser.add_argument("--entropy-coefficient", type=float, default=0.01)
    parser.add_argument("--max-grad-norm", type=float, default=1.0)
    parser.add_argument("--max-steps", type=int, default=1000)
    parser.add_argument("--device", choices=("cpu",), default="cpu")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def train(args: argparse.Namespace) -> dict[str, Any]:
    if args.resume_checkpoint and args.dry_run:
        raise ValueError("--resume-checkpoint and --dry-run cannot be combined")
    if args.epochs < 1 or args.games_per_epoch < 1 or args.max_steps < 1:
        raise ValueError("epochs, games-per-epoch, and max-steps must be positive")
    cell = 2 * len(args.opponent)
    if args.games_per_epoch % cell:
        raise ValueError("games-per-epoch must cover both seats for every opponent")
    if min(
        args.learning_rate,
        args.value_coefficient,
        args.max_grad_norm,
    ) <= 0.0 or args.entropy_coefficient < 0.0:
        raise ValueError("RL optimization hyperparameters are invalid")
    seed_cpu(args.seed)
    device = torch.device("cpu")
    il_payload, model = validate_il_handoff(args.input_checkpoint, device)
    input_hash = file_sha256(args.input_checkpoint)
    seeded_engine = verify_seeded_engine_wrapper(args.engine_dir)
    source_receipts = {
        "engine": engine_receipt(args.engine_dir),
        "baseline": agent_receipt(args.baseline),
        "opponents": {
            name: agent_receipt(directory) for name, directory in args.opponent
        },
    }
    contract = {
        "schema_version": RL_CHECKPOINT_SCHEMA,
        "algorithm": "on_policy_terminal_actor_critic",
        "input_il_checkpoint_sha256": input_hash,
        "il_dataset_sha256": ((il_payload.get("training") or {}).get("data_manifest") or {}).get("dataset_sha256"),
        "optimizer_handoff": "fresh_adamw_actor_and_value",
        "model_handoff": "strict_full_state",
        "seed": args.seed,
        "games_per_epoch": args.games_per_epoch,
        "learning_rate": args.learning_rate,
        "weight_decay": args.weight_decay,
        "value_coefficient": args.value_coefficient,
        "entropy_coefficient": args.entropy_coefficient,
        "max_grad_norm": args.max_grad_norm,
        "max_steps": args.max_steps,
        "device": "cpu",
        "source_receipts": source_receipts,
        "gold_action_labels": False,
        "replay_action_labels": False,
        "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
        "opponent_identity_model_features": False,
        "exact_opponent_deck_model_features": False,
    }
    preflight = {
        "stage": "rl",
        "dry_run": bool(args.dry_run),
        "input_checkpoint": str(args.input_checkpoint.resolve()),
        "input_checkpoint_sha256": input_hash,
        "seeded_engine": seeded_engine,
        "training": contract,
    }
    if args.dry_run:
        print(json.dumps(preflight, sort_keys=True), flush=True)
        return preflight
    if args.output_dir.exists() and any(args.output_dir.iterdir()) and not args.resume_checkpoint:
        raise FileExistsError("RL output directory is not empty; use --resume-checkpoint")
    ensure_engine_on_path(args.engine_dir)
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=args.learning_rate, weight_decay=args.weight_decay
    )
    policy_generator = torch.Generator(device="cpu").manual_seed(args.seed ^ 0x5A17C0DE)
    history: list[dict[str, Any]] = []
    start_epoch = 1
    game_id = 0
    if args.resume_checkpoint:
        payload = torch.load(args.resume_checkpoint, map_location=device, weights_only=False)
        if payload.get("checkpoint_schema") != RL_CHECKPOINT_SCHEMA:
            raise ValueError("resume checkpoint is not an IL→RL actor-critic checkpoint")
        if payload.get("training") != contract:
            raise ValueError("resume checkpoint training/source contract mismatch")
        model = _checkpoint_model(payload, device)
        optimizer = torch.optim.AdamW(
            model.parameters(), lr=args.learning_rate, weight_decay=args.weight_decay
        )
        optimizer.load_state_dict(payload["optimizer_state"])
        history = list(payload.get("history") or [])
        start_epoch = int(payload["epoch"]) + 1
        game_id = int(payload["next_game_id"])
        restore_rng_state(payload.get("rng_state") or {}, policy_generator)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for epoch in range(start_epoch, args.epochs + 1):
        games = []
        for _ in range(args.games_per_epoch):
            opponent, seat, engine_seed = paired_schedule(args.opponent, game_id, args.seed)
            reward, tensors, info = play_episode(
                args, model, opponent, game_id, seat, engine_seed, policy_generator
            )
            metrics = update_episode(
                model,
                optimizer,
                tensors,
                reward,
                value_coefficient=args.value_coefficient,
                entropy_coefficient=args.entropy_coefficient,
                max_grad_norm=args.max_grad_norm,
            )
            games.append({**info, "optimization": metrics})
            game_id += 1
        row = {
            "epoch": epoch,
            "mean_reward": sum(game["reward"] for game in games) / len(games),
            "games": games,
        }
        history.append(row)
        checkpoint = {
            "checkpoint_schema": RL_CHECKPOINT_SCHEMA,
            "model_config": model.config.to_dict(),
            "model_state": model.state_dict(),
            "optimizer_state": optimizer.state_dict(),
            "schema": SCHEMA.to_dict(),
            "training": contract,
            "epoch": epoch,
            "next_game_id": game_id,
            "history": history,
            "rng_state": capture_rng_state(policy_generator),
        }
        latest = args.output_dir / ("checkpoint_%04d.pt" % epoch)
        checkpoint_hash = atomic_torch_save(checkpoint, latest)
        atomic_torch_save(checkpoint, args.output_dir / "latest.pt")
        (args.output_dir / "history.json").write_text(
            json.dumps(history, indent=2, sort_keys=True) + "\n", encoding="ascii"
        )
        print(json.dumps({**row, "checkpoint_sha256": checkpoint_hash}, sort_keys=True), flush=True)
    result = {
        "stage": "rl",
        "completed_epoch": 0 if not history else history[-1]["epoch"],
        "next_game_id": game_id,
        "output_dir": str(args.output_dir.resolve()),
    }
    print(json.dumps(result, sort_keys=True), flush=True)
    return result


def main() -> int:
    train(build_parser().parse_args())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
