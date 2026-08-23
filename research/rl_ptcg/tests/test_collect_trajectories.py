import unittest
from pathlib import Path
import sys
import types
from unittest.mock import patch

from research.rl_ptcg.collect_trajectories import (
    build_episode_specs,
    build_manifest,
    collect_episode,
    label_terminal_records,
    partition_episode_specs,
    terminal_reward,
)
from research.rl_ptcg.trajectory import make_record


def observation():
    return {"current": {"yourIndex": 0, "players": [{}, {}]}, "select": {"option": [{"type": 1}]}}


class CollectTrajectoryTests(unittest.TestCase):
    def test_collect_episode_passes_the_recorded_seed_to_engine(self):
        captured = {}
        game = types.ModuleType("cg.game")

        def battle_start(_left, _right, *, seed):
            captured["seed"] = seed
            return {"current": {"result": 0}, "select": {"option": []}}, object()

        game.battle_start = battle_start
        game.battle_select = lambda action: None
        game.battle_finish = lambda: None
        package = types.ModuleType("cg")
        package.__path__ = []
        spec = {
            "episode_id": "seed-proof", "seed": 4242, "trainee_seat": 0,
            "opponent": "mirror", "opponent_dir": "opponent",
        }
        with patch.dict(sys.modules, {"cg": package, "cg.game": game}), patch(
            "research.rl_ptcg.collect_trajectories.load_agent", return_value=object()
        ), patch(
            "research.rl_ptcg.collect_trajectories.read_deck", return_value=[1] * 60
        ):
            collect_episode(spec, str(Path("baseline")), 1)
        self.assertEqual(4242, captured["seed"])

    def test_optional_empty_rule_action_is_value_only(self):
        game = types.ModuleType("cg.game")
        initial = {
            "current": {"yourIndex": 0, "result": -1, "players": [{}, {}]},
            "select": {"minCount": 0, "maxCount": 1, "option": [{"type": 1}]},
        }
        terminal = {
            "current": {"yourIndex": 0, "result": 0, "players": [{}, {}]},
            "select": {"option": []},
        }

        game.battle_start = lambda _left, _right, *, seed: (initial, object())

        def battle_select(action):
            self.assertEqual([], action)
            return terminal

        game.battle_select = battle_select
        game.battle_finish = lambda: None
        package = types.ModuleType("cg")
        package.__path__ = []
        trainee = lambda _observation: []
        opponent = lambda _observation: [0]
        spec = {
            "episode_id": "optional-empty", "seed": 7, "trainee_seat": 0,
            "opponent": "mirror", "opponent_dir": "opponent",
        }
        with patch.dict(sys.modules, {"cg": package, "cg.game": game}), patch(
            "research.rl_ptcg.collect_trajectories.load_agent",
            side_effect=[trainee, opponent],
        ), patch(
            "research.rl_ptcg.collect_trajectories.read_deck", return_value=[1] * 60
        ):
            records, summary = collect_episode(spec, str(Path("baseline")), 2)
        self.assertEqual("complete", summary["status"])
        self.assertEqual(1, len(records))
        self.assertFalse(records[0].policy_target)
        self.assertIsNone(records[0].rule_action)
        self.assertIsNone(records[0].selected_action)

    def test_schedule_is_deterministic_balanced_and_partitioned(self):
        specs = build_episode_specs([("a", "one"), ("b", "two")], 3, 19)
        self.assertEqual([0, 1, 0, 0, 1, 0], [item["trainee_seat"] for item in specs])
        self.assertEqual([19, 19, 20, 21, 21, 22], [item["seed"] for item in specs])
        shards = partition_episode_specs(specs, 2)
        self.assertEqual([0, 2, 4], [item["episode_number"] for item in shards[0]])
        self.assertEqual([1, 3, 5], [item["episode_number"] for item in shards[1]])

    def test_terminal_labels_apply_to_every_record_and_only_last_is_terminal(self):
        records = [make_record(observation(), "episode", step) for step in range(3)]
        labeled = label_terminal_records(records, 1, 1)
        self.assertEqual([1, 1, 1], [record.result for record in labeled])
        self.assertEqual([1.0, 1.0, 1.0], [record.reward for record in labeled])
        self.assertEqual([1.0 / 3] * 3, [record.value_weight for record in labeled])
        self.assertEqual([False, False, True], [record.terminal for record in labeled])
        self.assertEqual([False, False, False], [record.terminal for record in records])
        self.assertEqual((0, -1.0), terminal_reward(0, 1))
        self.assertEqual((-1, 0.0), terminal_reward(-1, 0))

    def test_manifest_counts_records_and_statuses(self):
        config = {"engine_dir": "engine", "baseline": "baseline", "opponents": ["a"], "seed": 3,
                  "max_steps": 10, "workers": 2}
        manifest = build_manifest(config, [
            {"worker": 1, "shard": "shard-001.jsonl", "records": 1, "episodes": [{"status": "error"}]},
            {"worker": 0, "shard": "shard-000.jsonl", "records": 2, "episodes": [{"status": "complete"}, {"status": "complete"}]},
        ], 3)
        self.assertEqual(3, manifest["record_count"])
        self.assertEqual({"complete": 2, "error": 1}, manifest["status_counts"])
        self.assertEqual(["shard-000.jsonl", "shard-001.jsonl"], [item["path"] for item in manifest["shards"]])


if __name__ == "__main__":
    unittest.main()
