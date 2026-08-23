"""Collect public behavior-cloning and terminal-value trajectories locally.

The native ``cg`` engine is process-global.  Workers therefore never share a
battle process, and each worker writes only its own JSONL shard.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
import multiprocessing as mp
from pathlib import Path
import random
import sys
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "infrastructure" / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ptcg_common import ensure_engine_on_path, load_agent, pushd, read_deck

try:
    from .encoding import SCHEMA
    from .trajectory import TrajectoryRecord, make_record, raw_action_indices, write_jsonl
except ImportError:
    from research.rl_ptcg.encoding import SCHEMA
    from research.rl_ptcg.trajectory import (
        TrajectoryRecord,
        make_record,
        raw_action_indices,
        write_jsonl,
    )


def parse_opponent(value: str) -> tuple[str, Path]:
    """Parse a public label and the local directory of an opponent."""
    name, separator, directory = value.partition("=")
    if not separator or not name or not directory:
        raise argparse.ArgumentTypeError("opponent must be name=directory")
    return name, Path(directory)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_sha256(value: Any) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def canonical_tree_sha256(directory: Path) -> str:
    """Hash sorted ``path NUL size NUL UPPER_SHA LF`` receipt rows."""
    root = directory.resolve()
    files = sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    rows = [
        "%s\0%d\0%s\n"
        % (
            path.relative_to(root).as_posix(),
            path.stat().st_size,
            file_sha256(path).upper(),
        )
        for path in files
    ]
    return hashlib.sha256("".join(rows).encode("utf-8")).hexdigest().upper()


def agent_receipt(directory: Path) -> dict[str, Any]:
    """Bind a locally executable rule agent without hashing generated caches."""
    root = directory.resolve()
    files = []
    for name in ("main.py", "deck.csv", "requirements.txt"):
        path = root / name
        if path.is_file():
            files.append({"path": name, "bytes": path.stat().st_size, "sha256": file_sha256(path)})
    if not any(row["path"] == "main.py" for row in files) or not any(
        row["path"] == "deck.csv" for row in files
    ):
        raise FileNotFoundError("rule agent requires main.py and deck.csv: " + str(root))
    return {"directory": str(root), "files": files, "receipt_sha256": canonical_sha256(files)}


def engine_receipt(directory: Path) -> dict[str, Any]:
    """Bind the seeded Python/native runtime surface used for collection."""
    root = directory.resolve()
    cg = root / "cg"
    candidates = [cg / "game.py", cg / "api.py"]
    candidates.extend(sorted(cg.glob("*.dll")))
    candidates.extend(sorted(cg.glob("*.so")))
    candidates.extend(sorted(cg.glob("*.dylib")))
    files = [
        {
            "path": path.relative_to(root).as_posix(),
            "bytes": path.stat().st_size,
            "sha256": file_sha256(path),
        }
        for path in candidates
        if path.is_file()
    ]
    if not any(row["path"] == "cg/game.py" for row in files) or len(files) < 3:
        raise FileNotFoundError("seeded engine runtime is incomplete: " + str(root))
    return {
        "directory": str(root),
        "files": files,
        "receipt_sha256": canonical_sha256(files),
        "canonical_tree_sha256": canonical_tree_sha256(root),
    }


def build_episode_specs(
    opponents: Iterable[tuple[str, Path]], games_per_opponent: int, seed: int
) -> list[dict[str, Any]]:
    """Create a stable, seat-balanced episode schedule.

    Each opponent's games alternate trainee seats independently, so an odd
    count differs by at most one game for that opponent.
    """
    specs: list[dict[str, Any]] = []
    seed_offset = 0
    for name, directory in opponents:
        for game_number in range(games_per_opponent):
            episode_number = len(specs)
            specs.append({
                "episode_id": "episode-%06d" % episode_number,
                "episode_number": episode_number,
                "opponent": str(name),
                "opponent_dir": str(Path(directory).resolve()),
                "trainee_seat": game_number % 2,
                # Both trainee seats in a pair use the identical engine seed.
                "seed": int(seed) + seed_offset + game_number // 2,
            })
        seed_offset += (games_per_opponent + 1) // 2
    return specs


def partition_episode_specs(specs: list[dict[str, Any]], workers: int) -> list[list[dict[str, Any]]]:
    """Assign deterministic episode specs to one shard per worker."""
    if workers < 1:
        raise ValueError("workers must be positive")
    return [list(specs[index::workers]) for index in range(workers)]


def terminal_reward(result: Any, trainee_seat: int) -> tuple[int, float]:
    """Return the winner result and unshaped value target for a completed game."""
    winner = int(result) if result in (0, 1) else -1
    reward = 1.0 if winner == trainee_seat else -1.0 if winner in (0, 1) else 0.0
    return winner, reward


def label_terminal_records(
    records: Iterable[TrajectoryRecord], result: Any, trainee_seat: int
) -> list[TrajectoryRecord]:
    """Attach one terminal value and equal episode mass to every public state."""
    values = list(records)
    if not values:
        return values
    winner, reward = terminal_reward(result, trainee_seat)
    value_weight = 1.0 / len(values)
    return [replace(record, terminal=index == len(values) - 1, result=winner,
                    reward=reward, value_weight=value_weight)
            for index, record in enumerate(values)]


def _error(stage: str, exc: BaseException) -> dict[str, str]:
    return {"stage": stage, "type": type(exc).__name__, "message": str(exc).encode("ascii", "backslashreplace").decode("ascii")}


def _seed_module(agent: Any, seed: int) -> None:
    module_random = getattr(getattr(agent, "module", None), "random", None)
    if hasattr(module_random, "seed"):
        module_random.seed(seed)


def _rule_scores(agent: Any, observation: dict[str, Any]) -> list[float]:
    """Score the converted legal options in exactly the raw option order."""
    module = getattr(agent, "module", None)
    agent_dir = getattr(agent, "agent_dir", None)
    convert = getattr(module, "to_observation_class", None)
    score_option = getattr(module, "score_option", None)
    if not callable(convert) or not callable(score_option) or agent_dir is None:
        raise AttributeError("baseline module requires to_observation_class and score_option")
    raw_options = (observation.get("select") or {}).get("option") or []
    converted = convert(observation)
    options = list(getattr(getattr(converted, "select", None), "option", []) or [])
    if len(options) != len(raw_options):
        raise ValueError("converted option count does not match raw public observation")
    scores: list[float] = []
    with pushd(agent_dir):
        for option in options:
            value = score_option(converted, option)
            score = value[0] if isinstance(value, tuple) else value
            score = float(score)
            if score != score or score in (float("inf"), -float("inf")):
                raise ValueError("score_option returned a non-finite score")
            scores.append(score)
    return scores


def collect_episode(spec: dict[str, Any], baseline_dir: str, max_steps: int) -> tuple[list[TrajectoryRecord], dict[str, Any]]:
    """Run one episode and encode trainee decisions plus public opponent-turn states."""
    from cg.game import battle_finish, battle_select, battle_start

    episode_id = str(spec["episode_id"])
    seed = int(spec["seed"])
    trainee_seat = int(spec["trainee_seat"])
    opponent_dir = Path(str(spec["opponent_dir"])).resolve()
    trainee_dir = Path(baseline_dir).resolve()
    try:
        random.seed(seed)
        trainee = load_agent(trainee_dir, "collector_trainee_%s" % episode_id.replace("-", "_"))
        opponent = load_agent(opponent_dir, "collector_opponent_%s" % episode_id.replace("-", "_"))
        _seed_module(trainee, seed)
        _seed_module(opponent, seed)
        trainee_deck = read_deck(trainee_dir / "deck.csv")
        opponent_deck = read_deck(opponent_dir / "deck.csv")
        decks = [trainee_deck, opponent_deck] if trainee_seat == 0 else [opponent_deck, trainee_deck]
        # Never fall back to the stock unseeded BattleStart.  A TypeError here
        # is an intentional hard failure proving that the configured engine is
        # not suitable for reproducible learning data.
        observation, start_data = battle_start(decks[0], decks[1], seed=seed)
    except Exception as exc:
        return [], {"episode_id": episode_id, "status": "error", "error": _error("start", exc)}
    if not observation:
        return [], {"episode_id": episode_id, "status": "error", "error": {
            "stage": "start", "type": str(getattr(start_data, "errorType", "StartError")),
            "message": "engine rejected battle start",
        }}

    records: list[TrajectoryRecord] = []
    final_observation = observation
    status = "truncated"
    error: dict[str, str] | None = None
    try:
        for step in range(max_steps):
            current = observation.get("current") or {}
            select = observation.get("select") or {}
            if current.get("result") not in (None, -1):
                status = "complete"
                break
            if not select.get("option"):
                status = "stopped"
                break
            player = int(current.get("yourIndex", 0))
            try:
                if player == trainee_seat:
                    # This call is intentionally first: baseline tracking globals update here.
                    action = trainee(observation)
                    indices = raw_action_indices(action)
                    if indices is None:
                        raise ValueError("rule agent returned a non-index action")
                    if indices:
                        scores = _rule_scores(trainee, observation)
                        records.append(make_record(
                            observation, episode_id, len(records), scores, action, action,
                            matchup=str(spec["opponent"]), opponent=str(spec["opponent"]),
                            opponent_deck=opponent_deck, seed=seed,
                        ))
                    else:
                        # minCount=0 prompts make [] a legal engine action, but
                        # the current option scorer has no STOP/count head. Keep
                        # the public state for terminal-value learning without
                        # pretending that an empty selection is a policy label.
                        records.append(make_record(
                            observation, episode_id, len(records), (), None, None,
                            matchup=str(spec["opponent"]), opponent=str(spec["opponent"]),
                            opponent_deck=opponent_deck, seed=seed,
                            policy_target=False,
                        ))
                else:
                    action = opponent(observation)
                    records.append(make_record(
                        observation, episode_id, len(records), (), None, None,
                        matchup=str(spec["opponent"]), opponent=str(spec["opponent"]),
                        opponent_deck=opponent_deck, seed=seed,
                        perspective_seat=trainee_seat, policy_target=False,
                    ))
                observation = battle_select(action)
                final_observation = observation
            except Exception as exc:
                error = _error("action", exc)
                status = "error"
                records = []  # Never publish a partial episode after an action failure.
                break
        else:
            status = "truncated"
    finally:
        battle_finish()

    result = ((final_observation or {}).get("current") or {}).get("result")
    if result not in (None, -1) and status == "truncated":
        status = "complete"
    if status == "complete":
        records = label_terminal_records(records, result, trainee_seat)
    summary: dict[str, Any] = {
        "episode_id": episode_id, "opponent": str(spec["opponent"]), "seed": seed,
        "trainee_seat": trainee_seat, "status": status, "records": len(records), "result": result,
    }
    if error is not None:
        summary["error"] = error
    return records, summary


def _worker(worker_id: int, specs: list[dict[str, Any]], config: dict[str, Any], queue: Any) -> None:
    ensure_engine_on_path(Path(config["engine_dir"]))
    shard_records: list[TrajectoryRecord] = []
    summaries: list[dict[str, Any]] = []
    for spec in specs:
        try:
            records, summary = collect_episode(spec, config["baseline"], int(config["max_steps"]))
        except Exception as exc:
            records, summary = [], {"episode_id": spec["episode_id"], "status": "error", "records": 0,
                                    "error": _error("worker", exc)}
        if summary.get("status") == "complete":
            shard_records.extend(records)
        summaries.append(summary)
    shard_name = "shard-%03d.jsonl" % worker_id
    write_jsonl(Path(config["output_dir"]) / shard_name, shard_records)
    queue.put({"worker": worker_id, "shard": shard_name, "episodes": summaries, "records": len(shard_records)})


def build_manifest(config: dict[str, Any], worker_results: list[dict[str, Any]], episode_count: int) -> dict[str, Any]:
    """Combine worker reports into a deterministic, public metadata manifest."""
    results = sorted(worker_results, key=lambda item: item["worker"])
    episodes = sorted(
        (episode for result in results for episode in result["episodes"]),
        key=lambda episode: str(episode.get("episode_id", "")),
    )
    counts: dict[str, int] = {}
    for episode in episodes:
        status = str(episode["status"])
        counts[status] = counts.get(status, 0) + 1
    manifest = {
        "format": "ptcg-public-rule-trajectory-v3",
        "provenance": {
            "label_source": "local_rule_agent",
            "gold_action_labels": False,
            "replay_action_labels": False,
            "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
            "strict_seeded_engine": True,
        },
        "engine_dir": str(config["engine_dir"]), "baseline": str(config["baseline"]),
        "opponents": list(config["opponents"]), "seed": int(config["seed"]),
        "max_steps": int(config["max_steps"]), "workers": int(config["workers"]),
        "source_receipts": dict(config.get("source_receipts") or {}),
        "episode_count": episode_count, "record_count": sum(result["records"] for result in results),
        "status_counts": counts, "shards": [{"worker": result["worker"], "path": result["shard"], "records": result["records"]} for result in results],
        "episodes": episodes,
    }
    manifest["schedule_sha256"] = canonical_sha256([
        {
            "episode_id": episode.get("episode_id"),
            "opponent": episode.get("opponent"),
            "trainee_seat": episode.get("trainee_seat"),
            "seed": episode.get("seed"),
        }
        for episode in episodes
    ])
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-dir", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--opponent", action="append", type=parse_opponent)
    parser.add_argument("--opponent-json", type=Path,
                        help="JSON object mapping opponent names to local directories.")
    parser.add_argument("--games-per-opponent", type=int, required=True)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-steps", type=int, default=1000)
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    opponents = list(args.opponent or [])
    if args.opponent_json:
        payload = json.loads(args.opponent_json.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise SystemExit("opponent-json must contain a name-to-directory object")
        opponents.extend((str(name), Path(path)) for name, path in payload.items())
    if not opponents:
        raise SystemExit("at least one --opponent or --opponent-json entry is required")
    if args.games_per_opponent < 2 or args.games_per_opponent % 2:
        raise SystemExit("games-per-opponent must be a positive even number for paired seats")
    if args.workers < 1 or args.max_steps < 1:
        raise SystemExit("workers and max-steps must be positive")
    if args.output_dir.exists() and any(args.output_dir.iterdir()):
        raise SystemExit("output-dir must be empty: " + str(args.output_dir))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    specs = build_episode_specs(opponents, args.games_per_opponent, args.seed)
    partitions = partition_episode_specs(specs, args.workers)
    source_receipts = {
        "engine": engine_receipt(args.engine_dir),
        "baseline": agent_receipt(args.baseline),
        "opponents": {
            name: agent_receipt(directory) for name, directory in opponents
        },
    }
    config = {"engine_dir": str(args.engine_dir.resolve()), "baseline": str(args.baseline.resolve()),
              "opponents": [name for name, _ in opponents], "seed": args.seed, "max_steps": args.max_steps,
              "workers": args.workers, "output_dir": str(args.output_dir.resolve()),
              "source_receipts": source_receipts}
    schema_path = args.output_dir / "schema.json"
    schema_path.write_text(
        json.dumps(SCHEMA.to_dict(), sort_keys=True, indent=2) + "\n",
        encoding="ascii",
    )
    context = mp.get_context("spawn")
    queue = context.Queue()
    processes = [context.Process(target=_worker, args=(worker_id, partition, config, queue))
                 for worker_id, partition in enumerate(partitions)]
    for process in processes:
        process.start()
    results = [queue.get() for _ in processes]
    for process in processes:
        process.join()
        if process.exitcode != 0:
            raise RuntimeError("worker %s exited with code %s" % (process.pid, process.exitcode))
    manifest = build_manifest(config, results, len(specs))
    for shard in manifest["shards"]:
        shard_path = args.output_dir / shard["path"]
        shard["bytes"] = shard_path.stat().st_size
        shard["sha256"] = file_sha256(shard_path)
    manifest["schema"] = {
        "path": "schema.json",
        "bytes": schema_path.stat().st_size,
        "sha256": file_sha256(schema_path),
        "version": SCHEMA.version,
    }
    manifest["dataset_sha256"] = canonical_sha256({
        "schedule_sha256": manifest["schedule_sha256"],
        "schema_sha256": manifest["schema"]["sha256"],
        "shards": [
            {"path": row["path"], "bytes": row["bytes"], "sha256": row["sha256"]}
            for row in manifest["shards"]
        ],
    })
    (args.output_dir / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="ascii")
    print(json.dumps({"episodes": len(specs), "records": manifest["record_count"], "status_counts": manifest["status_counts"]}, sort_keys=True))


if __name__ == "__main__":
    main()
