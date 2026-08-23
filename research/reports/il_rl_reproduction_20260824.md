# PTCG 公開情報調査と隔離 IL→RL 最小再現（2026-08-24）

## 結論

- 隔離研究パイプラインの実装・native収集・IL・on-policy RLスモークは完走した。
- 研究継続は **GO**、現行rule方策への採用とKaggle提出は **NO-GO**。
- 「上位陣でIL→RLが実証済みの完全公開解法」は確認できなかった。最も具体的な参加者開示も、コード、seed、checkpoint、raw評価を公開していない。
- 今回の成果は、上位公開の完全複製ではなく、公開事実とリポジトリ制約に沿う安全な最小再現である。

調査時刻は2026-08-24 05:25–06:10 JST。外部Kaggle書き込み、提出、Notebook/Discussion公開は行っていない。

## 公開情報の証拠区分

| 区分 | 公開内容 | 判断 |
|---|---|---|
| 公式仕様 | [Kaggle評価](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/overview/evaluation)と[CABT API](https://matsuoinstitute.github.io/cabt/api.html)は、legal option index、複数選択、不完全情報、ladder評価を規定する。 | 実装契約として採用。 |
| 参加者自己申告 | [Team Preferred 213tubo](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/discussion/735867)は、rating 1050以上のreplayによるBC、archetype別PPO、expert pool、117Mへの蒸留、deck別PPO、lethal rule guardを説明した。 | 最も具体的だが、コード・seed・checkpoint・raw評価がなく完全再現不能。 |
| 参加者自己申告 | [Anil Ozturk](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/discussion/736121)は、BC→PPO→MCTS、27 frozen opponents、BC補助lossを説明した。 | 構成参考。上位成功の独立検証ではない。 |
| 参加者自己申告 | [Ilia Iliev](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/discussion/735940)は、11 archetypesのleague PPOがBC超えを立証できなかったと報告した。 | RLが自動的にBCを改善しない負例。 |
| 参加者自己申告 | [純ILの報告](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/discussion/728071)は約21,000局・単一H200で3–4時間とし、self-play PPOは今後案としている。 | 「IL→RL成功」の証拠ではなく、ILの実用例。 |
| X自己申告 | [一時上位rule方策の報告1](https://x.com/yynm57/status/2089196381219209638)、[報告2](https://x.com/yynm57/status/2089199795923792337)は、MLなしのrule方策も一時上位に達したとしている。 | 上位=RLという推測を否定する補助証拠。Xはログイン壁・索引漏れがあり網羅性は保証しない。 |
| 公開実装 | [wuisabel-gif](https://github.com/wuisabel-gif/pokemon_tcg_ai_battle)はBC/PUCT scaffoldを公開するが本番方策はrule-based。[rahulsiiitm](https://github.com/rahulsiiitm/ptcg-rl-agent)はPPO提出342からruleへpivotした。 | 再利用可能な参考・負例。上位完全実装ではない。 |

関連理論は [DAgger](https://proceedings.mlr.press/v15/ross11a.html)、[PPO](https://arxiv.org/abs/1707.06347)、[invalid-action masking](https://arxiv.org/abs/2006.14171)、[PSRO](https://arxiv.org/abs/1711.00832) を参照した。

## 公開leaderboardと上位対戦履歴

2026-08-24 05:30 JSTの[公開leaderboard](https://www.kaggle.com/competitions/pokemon-tcg-ai-battle/leaderboard)上位は Luca 1362.7、KawattaTaido 1296.1、flg 1260.8、Unown Gradiant 1251.1、Azat Akhtyamov 1242.9 だった。Lucaの公開履歴では05:18 JSTにKawattaTaidoへ勝利したepisode `97878587` を確認した。

認証不要の公式daily dataset `pokemon-tcg-ai-battle-episodes-2026-08-22` のmanifest SHA-256は `396AFD03EE46CAA8F413E6DB60E20A9C3FD7969B5F532D423BBF598E44421A0D`。`avg_score`上位10局を取得し、全JSONでfilename=EpisodeId、両agent `DONE`、勝敗整合を親タスクが再確認した。

| Episode | avg / min score | 対戦・勝者 | JSON SHA-256先頭 |
|---:|---:|---|---|
| 97182989 | 1329.136 / 1307.018 | flg vs Luca、flg | C9BB6912 |
| 96965723 | 1326.887 / 1298.669 | KawattaTaido vs Luca、Luca | 097C87F9 |
| 96917503 | 1324.614 / 1297.363 | Luca vs KawattaTaido、Luca | 2C8DC62A |
| 96977560 | 1323.245 / 1287.888 | KawattaTaido vs Luca、Luca | 4EBBD9CB |
| 97147277 | 1322.054 / 1292.692 | flg vs Luca、flg | 331B9435 |
| 97134929 | 1322.054 / 1286.987 | Luca vs flg、flg | E12EE5D7 |
| 96893377 | 1321.997 / 1297.937 | Luca vs KawattaTaido、Luca | 3AD0764A |
| 96881507 | 1320.527 / 1301.785 | Luca vs KawattaTaido、Luca | E5DC6164 |
| 96869648 | 1320.527 / 1305.804 | Luca vs KawattaTaido、KawattaTaido | 33F92A0D |
| 96846024 | 1320.482 / 1303.311 | Luca vs KawattaTaido、Luca | B14AA052 |

取得先は `_local_generated/analysis_outputs/top_public_refresh_20260824/episodes/2026-08-22-top-avg-score`。checked deck extractorの出力hashは `archetypes.csv=6664A0C5…CDB931`、`decks.csv=5CE844AF…D2D9AF93`、`deck_cards.csv=639D1463…43FB4E`。20 deck rowは全て60枚で、marker照合はDragapult 13、Kangaskhan/Crustle 7だった。これらのreplay actionはILラベルに使用していない。

低コスト収集タブの既存 `download_episode_samples.py --selection top-avg-score` は、公開一覧1ページ目に`manifest.csv`が現れずexit 1となった。親タスクはdaily manifestの公式公開downloadへ切り替えた。この失敗は隠さず、失敗manifest commit `5a96404f…` として分離した。

## 既存ローカル負例

- PPO 4/12/24 epochはすべて `261/320`で、実効action変化がなかった。
- complete-action BCは `229–248/320`、rule baselineは `261/320`。Historical-Silver対面はBC `33.33%`、baseline `57.5%`。
- DAgger round 1後も `745/960=77.60%`でbaseline `81.56%`未満。teacher top-1は約86–87%、multi-select exactは約75%だった。

従って「IL checkpointが作れた」だけではRL開始・昇格の強度根拠にならない。

## 実装した隔離経路

入口は `research.rl_ptcg.il_rl_pipeline`、設定は `research/rl_ptcg/configs/historical_silver_il_rl_v1.json`。

1. Historical-Silver exact sourceをhash固定し、両席同一seedでlocal rule trajectoryを収集する。
2. manifestがengine、teacher、opponents、schema、paired schedule、shardsをSHA-256で拘束する。
3. public observationとlegal optionsだけでpolicy/value BCを行う。
4. IL全model stateを引き継ぎ、RL optimizerは新規AdamWで開始する。
5. terminal `±1/0` のon-policy actor-criticを両席・固定opponent populationで実行する。
6. model、optimizer、history、Python/Torch/policy RNGをatomic checkpointへ保存し、同一contractだけresumeする。

Gold/public replay action、replay由来opponent proxy、外部opponent名、既知60枚opponent deckはモデル入力・targetに入らない。名前とdeckはsplit・集計metadataだけに残る。`minCount=0`の合法な空selectionは、現モデルにSTOP/count headがないためpolicyラベルに偽装せずvalue-only stateとし、runtimeはrule fallbackを使う。

実装レビューで修正した問題は、repo内outputの誤拒否、entropy勾配detach、評価時metadata漏洩、BC optimizerのRL誤継承、Windows依存tree順序、bytecode cacheを含む非可搬engine receipt、合法空selectionの偽policy labelである。

## 検証結果とartifact

- 変更対象23テストと、空selection修正後の狭い12テスト再実行は成功。`compileall`も成功。
- dry-runは実engineの11 stable files receipt `DAAD95164512EA3F210B4679840FE2CD631300044A6E5F49C41642EABD823089`を検証し、書込み・学習なしで全commandを表示した。
- native収集は16/16局完走、2,014 records、8 paired cells、dataset SHA-256 `A917DD3916F8C7C5AD91737361C847FFFF9408AE9F6E65FF327939209D0B0477`。
- ILはtrain 1,717 / validation 297、6 epochでearly stop。best checkpoint `792AEAA80E0CE6221BBD2FD285521B2B75074402435C627F807B3E1C926AFBAB`。
- native RL工学スモークは5 epoch・40局を完走し、latest checkpoint `835ED54632A0F9331BCB94E3E298A143BC11179656492381A84E3A75483B442C`。
- Sol-Ultraの独立再計算でもraw RL結果は3勝37敗、40 unique `(opponent, seat, seed)`、duplicate/missing 0、fallback 17 / 2,016 decisions・15 / 40 gamesで親再計算と一致した。game rowにはaction error、timeout、max-step、exit codeの独立列がないため、その監査まではできない。
- 判定は、native配線の工学スモークが条件付きGO、IL gate後の実質的RL継続がNO-GO、性能昇格・提出がNO-GOである。

run rootは `_local_generated/analysis_outputs/rl_ptcg_il_rl/historical_silver_v1`、pipeline state SHA-256は `7C3E1F2D4057F56FEF1F68BEC3BA952657F14AAE955C62395B44ED35ADC1CEB5`。初回validator失敗出力は削除せず、隣の `historical_silver_v1_failed_empty_label_20260824` へ退避した。

## 再開方法と次のゲート

同じrunをsource/artifact改変検知つきで再確認するコマンド:

```powershell
.\.venv-rl\Scripts\python.exe -B -m research.rl_ptcg.il_rl_pipeline `
  --config research\rl_ptcg\configs\historical_silver_il_rl_v1.json `
  --engine-dir _local_generated\analysis_outputs\cynthia_v9_vs_v11_poffin_role_selection_20260713\seeded_engine `
  --resume
```

新規学習は設定を別名へ複製し、`output_dir`、seed、game数、opponent populationを新しいimmutable specとして変更してからdry-runする。既存pilot runは上書きしない。

次に必要なのは、20,000 teacher games以上への拡張、frozen population、3 training seeds、prompt family別・multi-select exact sequence各98%以上のBC gate、rule baselineとのpaired non-inferiority、Historical-Silver保護対面、action error/max-step/fallback 0の評価である。現在のactor-criticは公開されたPPOの完全再現ではないため、clipped PPO/KL制約・旧方策固定batchを追加するまでは「上位IL→PPO再現」と呼ばない。
