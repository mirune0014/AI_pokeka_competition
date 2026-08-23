# Sparse residual policy RL

## Isolated Historical-Silver IL → RL path

The config-driven path in `il_rl_pipeline.py` is a research-only exception to
the rule-agent mainline. It never edits, packages, evaluates for promotion, or
submits the strongest rule-based agent. Its teacher is the tracked exact
Historical-Silver source:

- `archaludon/baseline/historical_silver_archaludon_54495224/main.py`
  (`F4B578453C9D953BE94885144DD50E05DBA4510DF3340BE27ADE07495896046E`)
- the matching `deck.csv`
  (`08421AE98D080A1EE3BA28F93DA0A99C79287A2BC6F57529FDA2E4CA56CC7C6A`)

The protected strength/evaluation copy is a different path,
`opponents/isolated_rule_agents/orbit_transfer_archaludon_20260715/baseline_exact`.
Preflight rejects using that protected copy as a teacher or training opponent.

Only complete, locally seeded rule-agent trajectories emitted by
`collect_trajectories.py` are accepted as IL labels. The manifest binds the
engine, teacher, opponents, schema, schedule, shards, and paired-seat seeds by
SHA-256. Gold actions, public/Kaggle replay actions, and replay-derived policy
proxies are rejected. Upper-tier replays remain diagnosis/evaluation data only.

Opponent names and exact 60-card deck lists may remain in trajectory metadata
for split and aggregate reporting. Both are forcibly mapped to unknown/empty
model inputs in IL and RL, are absent from targets, and the checkpoint records
that leakage guard. The on-policy RL stage uses only public observation
features, current legal options, and the Historical-Silver rule scores.

The old historical PPO experiment under `research/experiments/...` is not an
execution dependency: its ignored frozen teacher/engine inputs no longer exist
in this worktree. Supply the checked seeded engine as a config path or with
`--engine-dir`. Preflight requires the stable runtime/source tree SHA-256
`DAAD95164512EA3F210B4679840FE2CD631300044A6E5F49C41642EABD823089`
over 11 sorted `relative_path\0size\0UPPERCASE_file_sha256\n` rows, and reports
a missing external artifact without writing anything. Interpreter-generated
`__pycache__` files are deliberately excluded; the older historical 26-row
tree receipt included cache artifacts and is not a portable preflight.

From the repository root, inspect the exact plan first (no output or training):

```powershell
python -B -m research.rl_ptcg.il_rl_pipeline `
  --config research/rl_ptcg/configs/historical_silver_il_rl_v1.json `
  --engine-dir C:\path\to\parent-workspace\_local_generated\analysis_outputs\cynthia_v9_vs_v11_poffin_role_selection_20260713\seeded_engine `
  --dry-run
```

Start only deterministic rule-trajectory collection, then inspect its manifest:

```powershell
python -B -m research.rl_ptcg.il_rl_pipeline `
  --config research/rl_ptcg/configs/historical_silver_il_rl_v1.json `
  --engine-dir C:\path\to\parent-workspace\_local_generated\analysis_outputs\cynthia_v9_vs_v11_poffin_role_selection_20260713\seeded_engine `
  --until-stage collect
```

After review, omit `--until-stage` to run IL and RL. Resume an interrupted run
with the identical config and engine using `--resume`. IL resumes model,
optimizer, data-loader RNG, Python RNG, and Torch RNG from the latest atomic
checkpoint. The RL handoff retains the entire IL model but intentionally starts
a fresh AdamW optimizer; subsequent RL resume restores model, optimizer,
schedule position, policy RNG, Python RNG, and Torch RNG.

The allowed CPU-only smoke test is:

```powershell
python -B -m unittest -v research.rl_ptcg.tests.test_il_rl_pipeline
```

This does not start a native-engine training run; it exercises provenance,
action masks, metadata leakage guards, IL checkpoint creation/handoff, exact IL
resume, seeded sampling, and dry-run planning with synthetic data.

## Existing sparse residual path

This package learns small, visible-state corrections to an existing rule agent.
Zero weights use the rule ordering; training only samples from the top-N baseline
candidates and always returns the same number of option indices as the rule agent.

Run local training (do not use a Kaggle archive as `--baseline`; extract it first):

```powershell
python rl_ptcg/train_reinforce.py --engine-dir analysis_outputs/rl_policy_value/seeded_engine --baseline submission_archaludon_current_purecopy --opponent arch=submission_archaludon_current_purecopy --epochs 5 --games-per-epoch 8 --seed 7 --top-n 4 --learning-rate 0.01 --temperature 1.0 --output-dir rl_runs/example
```

For policy comparisons and terminal-reward optimization, build and use the
seeded local engine. The stock `BattleStart` ignores Python seeds and uses
`std::random_device`, so it is not suitable for paired A/B evaluation.

```powershell
powershell -ExecutionPolicy Bypass -File tools/build_seeded_engine.ps1
python -m rl_ptcg.train_cem --engine-dir analysis_outputs/rl_policy_value/seeded_engine ...
```

The seeded DLL is a local evaluation artifact. Submission archives continue to
use the competition-provided runtime binaries.

Build an immutable submission copy:

```powershell
python rl_ptcg/build_submission.py --baseline submission_archaludon.tar.gz --weights rl_runs/example/weights.json --top-n 3 --residual-cap 0.35 --output-dir rl_runs/submission --archive rl_runs/submission.tar.gz
```

Verify an empty-weight build against the exact baseline action-by-action:

```powershell
python rl_ptcg/verify_zero_equivalence.py --engine-dir submission_archaludon --baseline path/to/extracted_baseline --residual path/to/zero_weight_build --opponent meta_agents/alakazam_psychic_public_simple --games 4 --seed 7000
```

`residual_policy.py` extracts sparse features only from the current observation,
baseline callbacks, and selected options. It uses Plackett-Luce sampling without
replacement during training and deterministic argmax for inference. The trainer
uses terminal win/loss/draw reward plus prize-difference shaping, a moving baseline
per opponent, L2 decay, and bounded weights. It loads fresh Python agent modules
for every game, but the native engine remains process-global, so games are run
sequentially. This is a deliberately conservative policy layer, not a full state
value learner; it cannot recover from baseline actions absent from the top-N pool.
Unselected negative-score options are excluded from exploration, and the learned
logit correction is capped. Use `--weights PATH` with `--evaluate` to evaluate a
checkpoint, or without `--evaluate` to resume training from it.
The default `--feature-scope matchup` updates only matchup-conditioned features,
so a correction learned against one recognized archetype does not alter another.
Use `filter_weights.py` to keep only matchup namespaces that pass holdout gates;
this is also how corrections for the baseline's broad `generic` bucket are
removed before packaging.
