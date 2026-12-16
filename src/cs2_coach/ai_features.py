"""AI 特征白名单。本地可视化侧车与常用武器统计不得越过此边界。"""
FIELDS = frozenset("""steamid name status headshot_rate accuracy accuracy_by_weapon
rifle_first_shot_movement trade_kill_rate traded_death_rate mean_trade_delay_seconds
clutch_success_rate clutches_by_size kast survival_rate opening_duel_win_rate sniper
multikill_rounds utility economy_by_round kast_by_round evidence splits local_rating rws
playstyle coordination personal_round_context""".split())


def player_features(row):
    return {key: value for key, value in row.items() if key in FIELDS}


def document(features):
    return {**{key: features[key] for key in ('schema_version', 'policy', 'coverage') if key in features},
            'players': [player_features(row) for row in features['players']]}
