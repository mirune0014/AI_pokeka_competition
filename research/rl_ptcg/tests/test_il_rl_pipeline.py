import argparse
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import torch

from research.rl_ptcg.checkpointing import file_sha256
from research.rl_ptcg.collect_trajectories import (
    agent_receipt,
    canonical_sha256,
    engine_receipt,
)
from research.rl_ptcg.encoding import SCHEMA
from research.rl_ptcg.il_rl_pipeline import (
    PIPELINE_SCHEMA,
    ROOT,
    build_commands,
    canonical_tree_sha256,
    load_and_preflight_config,
)
from research.rl_ptcg.train_actor_critic import (
    sample_masked_without_replacement,
    update_episode,
    validate_il_handoff,
    verify_seeded_engine_wrapper,
)
from research.rl_ptcg.train_policy_value import collate, train, validation_episode
from research.rl_ptcg.search_expert import load_value_model, predict_public_value
from research.rl_ptcg.trajectory import make_record, write_jsonl
from research.rl_ptcg.trajectory_validation import validate_rule_trajectory_dataset


def make_agent(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "main.py").write_text("def agent(obs):\n    return [0]\n", encoding="ascii")
    (path / "deck.csv").write_text("\n".join(["1"] * 60) + "\n", encoding="ascii")


def make_engine(path: Path) -> None:
    cg = path / "cg"
    cg.mkdir(parents=True)
    (cg / "game.py").write_text(
        "def battle_start(deck0, deck1, seed=None):\n    return {}, None\n",
        encoding="ascii",
    )
    (cg / "api.py").write_text("# seeded wrapper\n", encoding="ascii")
    (cg / "cg.dll").write_bytes(b"seeded-test-engine")
    # Keep a mixed-case filename so receipt order cannot silently depend on
    # Windows Path ordering/normalization.
    (cg / "Export.lib").write_bytes(b"seeded-test-import-library")


def observation(seat: int) -> dict:
    return {
        "current": {"yourIndex": seat, "players": [{}, {}]},
        "select": {"option": [{"type": 1}, {"type": 2}]},
    }


def assert_nested_equal(testcase: unittest.TestCase, left, right) -> None:
    if isinstance(left, torch.Tensor):
        testcase.assertIsInstance(right, torch.Tensor)
        testcase.assertTrue(torch.equal(left, right))
    elif isinstance(left, dict):
        testcase.assertEqual(set(left), set(right))
        for key in left:
            assert_nested_equal(testcase, left[key], right[key])
    elif isinstance(left, (list, tuple)):
        testcase.assertEqual(type(left), type(right))
        testcase.assertEqual(len(left), len(right))
        for left_value, right_value in zip(left, right):
            assert_nested_equal(testcase, left_value, right_value)
    else:
        testcase.assertEqual(left, right)


def make_dataset(root: Path, baseline: Path, opponent: Path, engine: Path) -> Path:
    dataset = root / "trajectories"
    dataset.mkdir()
    records = []
    episodes = []
    pair = 0
    while len(episodes) < 12:
        for seat in (0, 1):
            episode_id = "episode-%03d-seat%d" % (pair, seat)
            reward = 1.0 if pair % 2 == 0 else -1.0
            records.append(make_record(
                observation(seat), episode_id, 0, [2.0, 0.0], [0], [0],
                terminal=True, result=seat if reward > 0 else 1 - seat,
                reward=reward, matchup="mirror", opponent="mirror", seed=100 + pair,
                legal_action_mask=[True, True],
            ))
            episodes.append({
                "episode_id": episode_id,
                "opponent": "mirror",
                "seed": 100 + pair,
                "trainee_seat": seat,
                "status": "complete",
                "records": 1,
                "result": seat if reward > 0 else 1 - seat,
            })
        pair += 1
    # Prove the chosen deterministic split is non-empty before invoking training.
    split = {validation_episode(row["episode_id"], 0.4) for row in episodes}
    if split != {False, True}:
        raise AssertionError("test episode ids did not span the deterministic split")

    shard = dataset / "shard-000.jsonl"
    write_jsonl(shard, records)
    schema_path = dataset / "schema.json"
    schema_path.write_text(
        json.dumps(SCHEMA.to_dict(), indent=2, sort_keys=True) + "\n", encoding="ascii"
    )
    schedule = [
        {
            "episode_id": row["episode_id"],
            "opponent": row["opponent"],
            "trainee_seat": row["trainee_seat"],
            "seed": row["seed"],
        }
        for row in episodes
    ]
    shard_receipt = {
        "worker": 0,
        "path": "shard-000.jsonl",
        "records": len(records),
        "bytes": shard.stat().st_size,
        "sha256": file_sha256(shard),
    }
    schema_receipt = {
        "path": "schema.json",
        "bytes": schema_path.stat().st_size,
        "sha256": file_sha256(schema_path),
        "version": SCHEMA.version,
    }
    schedule_hash = canonical_sha256(schedule)
    dataset_hash = canonical_sha256({
        "schedule_sha256": schedule_hash,
        "schema_sha256": schema_receipt["sha256"],
        "shards": [{key: shard_receipt[key] for key in ("path", "bytes", "sha256")}],
    })
    manifest = {
        "format": "ptcg-public-rule-trajectory-v3",
        "provenance": {
            "label_source": "local_rule_agent",
            "gold_action_labels": False,
            "replay_action_labels": False,
            "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
            "strict_seeded_engine": True,
        },
        "engine_dir": str(engine.resolve()),
        "baseline": str(baseline.resolve()),
        "opponents": ["mirror"],
        "seed": 100,
        "max_steps": 10,
        "workers": 1,
        "source_receipts": {
            "engine": engine_receipt(engine),
            "baseline": agent_receipt(baseline),
            "opponents": {"mirror": agent_receipt(opponent)},
        },
        "episode_count": len(episodes),
        "record_count": len(records),
        "status_counts": {"complete": len(episodes)},
        "shards": [shard_receipt],
        "episodes": episodes,
        "schedule_sha256": schedule_hash,
        "schema": schema_receipt,
        "dataset_sha256": dataset_hash,
    }
    manifest_path = dataset / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="ascii"
    )
    return manifest_path


class IsolatedIlRlPipelineTests(unittest.TestCase):
    def test_validator_rejects_replay_labels_and_incomplete_schedule(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            baseline, opponent, engine = root / "baseline", root / "opponent", root / "engine"
            make_agent(baseline)
            make_agent(opponent)
            make_engine(engine)
            manifest = make_dataset(root, baseline, opponent, engine)
            original = json.loads(manifest.read_text(encoding="ascii"))
            changed = json.loads(json.dumps(original))
            changed["provenance"]["replay_action_labels"] = True
            manifest.write_text(json.dumps(changed), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "provenance"):
                validate_rule_trajectory_dataset(manifest)
            changed = json.loads(json.dumps(original))
            changed["episodes"][0]["status"] = "truncated"
            manifest.write_text(json.dumps(changed), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "complete episodes"):
                validate_rule_trajectory_dataset(manifest)

    def test_manifest_il_checkpoint_handoff_and_exact_resume_smoke(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            baseline, opponent, engine = root / "baseline", root / "opponent", root / "engine"
            make_agent(baseline)
            make_agent(opponent)
            make_engine(engine)
            manifest = make_dataset(root, baseline, opponent, engine)
            receipt = validate_rule_trajectory_dataset(manifest)
            self.assertEqual("local_rule_agent", receipt["label_source"])
            output = root / "il"
            args = argparse.Namespace(
                data=[manifest.parent], data_manifest=manifest, validation_data=[],
                output_dir=output, epochs=1, batch_size=4, learning_rate=0.001,
                weight_decay=0.0001, value_weight=0.5, policy_weight=1.0,
                changed_policy_weight=1.0, best_metric="value_loss",
                validation_fraction=0.4, validation_group="episode",
                exclude_opponent=[], seed=77, max_records=None, device="cpu",
                hidden_dim=16, option_hidden_dim=8, card_embedding_dim=4,
                matchup_embedding_dim=4, deck_embedding_dim=4, dropout=0.0,
                rule_prior_scale=1.0, residual_logit_cap=1.0,
                ignore_opponent_deck=True, ignore_opponent_features=True,
                patience=2, min_epochs=1,
                resume_checkpoint=None, dry_run=False,
            )
            train(args)
            first = output / "checkpoint_0001.pt"
            self.assertTrue(first.is_file())
            args.epochs = 2
            args.resume_checkpoint = first
            train(args)
            second = output / "checkpoint_0002.pt"
            self.assertTrue(second.is_file())
            uninterrupted_output = root / "il-uninterrupted"
            uninterrupted = argparse.Namespace(**vars(args))
            uninterrupted.output_dir = uninterrupted_output
            uninterrupted.resume_checkpoint = None
            train(uninterrupted)
            resumed_payload = torch.load(second, map_location="cpu", weights_only=False)
            continuous_payload = torch.load(
                uninterrupted_output / "checkpoint_0002.pt",
                map_location="cpu",
                weights_only=False,
            )
            for key in ("model_state", "optimizer_state", "history", "rng_state"):
                assert_nested_equal(self, resumed_payload[key], continuous_payload[key])
            payload, model = validate_il_handoff(output / "best.pt", torch.device("cpu"))
            self.assertEqual(77, payload["training"]["seed"])
            self.assertIsNotNone(model)
            inference_model = load_value_model(output / "best.pt")
            left_value = predict_public_value(
                inference_model, observation(0), 0, "alakazam", [1] * 60
            )
            right_value = predict_public_value(
                inference_model, observation(0), 0, "great_tusk", [2] * 60
            )
            self.assertEqual(left_value, right_value)

    def test_masked_sampler_is_seeded_and_never_selects_masked_option(self):
        logits = torch.tensor([0.1, 100.0, 0.2], requires_grad=True)
        mask = torch.tensor([True, False, True])
        left = sample_masked_without_replacement(
            logits, mask, 2, torch.Generator().manual_seed(5)
        )
        right = sample_masked_without_replacement(
            logits, mask, 2, torch.Generator().manual_seed(5)
        )
        self.assertEqual(left[0], right[0])
        self.assertEqual({0, 2}, set(left[0]))
        left[1].backward()
        self.assertEqual(0.0, float(logits.grad[1]))

    def test_entropy_regularizer_has_legal_logit_gradient_only(self):
        logits = torch.tensor([-0.7, 50.0, 1.2], requires_grad=True)
        mask = torch.tensor([True, False, True])
        _selected, _log_probability, entropy = sample_masked_without_replacement(
            logits, mask, 1, torch.Generator().manual_seed(11)
        )
        entropy.backward()
        self.assertGreater(abs(float(logits.grad[0])), 1e-6)
        self.assertGreater(abs(float(logits.grad[2])), 1e-6)
        self.assertEqual(0.0, float(logits.grad[1]))

    def test_actor_critic_cpu_update_changes_parameters(self):
        model = torch.nn.Linear(1, 2)
        optimizer = torch.optim.AdamW(model.parameters(), lr=0.01)
        output = model(torch.ones((1, 1)))[0]
        action_logits = torch.stack((output[0], output[1]))
        log_probability = torch.log_softmax(action_logits, dim=0)[0].reshape(1)
        probability = torch.softmax(action_logits, dim=0)
        entropy = (-(probability * torch.log_softmax(action_logits, dim=0)).sum()).reshape(1)
        before = [parameter.detach().clone() for parameter in model.parameters()]
        metrics = update_episode(
            model,
            optimizer,
            {
                "values": output[1].reshape(1),
                "log_probabilities": log_probability,
                "entropies": entropy,
            },
            1.0,
            value_coefficient=0.5,
            entropy_coefficient=0.01,
            max_grad_norm=1.0,
        )
        self.assertIsNotNone(metrics)
        self.assertTrue(any(
            not torch.equal(left, right)
            for left, right in zip(before, model.parameters())
        ))

    def test_opponent_identity_and_exact_deck_are_metadata_only(self):
        left = make_record(
            observation(0), "left", 0, [1.0, 0.0], [0], [0],
            opponent="secret-a", matchup="secret-a", opponent_deck=[1] * 60,
        )
        right = make_record(
            observation(0), "right", 0, [1.0, 0.0], [0], [0],
            opponent="secret-b", matchup="secret-b", opponent_deck=[2] * 60,
        )
        batch = collate([left, right], use_opponent_features=False)
        self.assertEqual([0, 0], batch["matchup_ids"].tolist())
        self.assertTrue(bool(batch["opponent_deck"].eq(-1).all()))
        self.assertNotEqual(batch["metadata"][0][0], batch["metadata"][1][0])

    def test_config_preflight_uses_external_engine_and_dry_plan_writes_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            baseline, evaluation, opponent, engine = (
                root / "baseline", root / "evaluation", root / "opponent", root / "engine"
            )
            for path in (baseline, evaluation, opponent):
                make_agent(path)
            make_engine(engine)
            verify_seeded_engine_wrapper(engine)
            receipt_rows = "".join(
                "%s\0%d\0%s\n"
                % (
                    path.relative_to(engine).as_posix(),
                    path.stat().st_size,
                    file_sha256(path).upper(),
                )
                for path in sorted(
                    (item for item in engine.rglob("*") if item.is_file()),
                    key=lambda item: item.relative_to(engine).as_posix(),
                )
            )
            self.assertEqual(
                hashlib.sha256(receipt_rows.encode("utf-8")).hexdigest().upper(),
                canonical_tree_sha256(engine),
            )
            output = root / "run"
            config = {
                "schema_version": PIPELINE_SCHEMA,
                "seed": 123,
                "output_dir": str(output),
                "engine_dir": str(root / "missing-engine"),
                "expected_engine_tree_sha256": canonical_tree_sha256(engine),
                "baseline": {
                    "path": str(baseline),
                    "expected_sha256": {
                        "main.py": file_sha256(baseline / "main.py"),
                        "deck.csv": file_sha256(baseline / "deck.csv"),
                    },
                },
                "evaluation_anchor": {"path": str(evaluation)},
                "opponents": [{"name": "mirror", "path": str(opponent)}],
                "collection": {"games_per_opponent": 2, "workers": 1, "max_steps": 10},
                "il": {
                    "epochs": 1, "batch_size": 4, "learning_rate": 0.001,
                    "weight_decay": 0.0001, "value_weight": 0.5, "policy_weight": 1.0,
                    "validation_fraction": 0.4, "validation_group": "episode",
                    "patience": 1, "min_epochs": 1,
                },
                "rl": {
                    "epochs": 1, "games_per_epoch": 2, "max_steps": 10,
                    "learning_rate": 0.00001, "weight_decay": 0.0001,
                    "value_coefficient": 0.5, "entropy_coefficient": 0.01,
                    "max_grad_norm": 1.0,
                },
                "safety": {
                    "teacher_source": "historical_silver_local_rule_trajectory",
                    "gold_action_labels": False, "replay_action_labels": False,
                    "upper_tier_replay_usage": "diagnostics_and_evaluation_only",
                    "device": "cpu", "opponent_identity_model_features": False,
                    "exact_opponent_deck_model_features": False,
                },
            }
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(FileNotFoundError, "--engine-dir"):
                load_and_preflight_config(config_path)
            resolved = load_and_preflight_config(config_path, engine_override=engine)
            commands = build_commands(resolved)
            self.assertIn("research.rl_ptcg.train_actor_critic", commands["rl"])
            self.assertFalse(output.exists())
            config["output_dir"] = str(
                ROOT / "_local_generated" / "analysis_outputs" / "il_rl_preflight_test_only"
            )
            config_path.write_text(json.dumps(config), encoding="utf-8")
            repo_local = load_and_preflight_config(config_path, engine_override=engine)
            self.assertTrue(repo_local["output_dir"].is_relative_to(ROOT))


if __name__ == "__main__":
    unittest.main()
