"""
test_individual.py — Tests para análisis 100% individual y persistencia local Parquet.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.data_loader import MatchV5Client, player_slug
from src.individual import (
    compute_champion_pool,
    compute_individual_features,
    compute_individual_gold_diff,
    filter_player_rows,
    plot_impact_evolution,
    plot_individual_death_map,
    plot_individual_gold_curve,
)


def _make_sample_matches() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    roles = ["TOP", "JUNGLE", "MID", "BOT", "SUPPORT"]
    p_rows, t_rows, e_rows = [], [], []

    for m_idx, (mid, win_blue, champ_target, role_target) in enumerate([
        ("LA2_1001", True, "Viego", "JUNGLE"),
        ("LA2_1002", False, "LeeSin", "JUNGLE"),
        ("LA2_1003", True, "Viego", "JUNGLE"),
    ]):
        for i, role in enumerate(roles):
            pid_b = i + 1
            pid_r = i + 6
            is_target = role == role_target
            p_rows.append({
                "match_id": mid,
                "participant_id": pid_b,
                "puuid": "target-puuid" if is_target else f"ally-puuid-{pid_b}",
                "game_name": "Jöta" if is_target else f"Ally{pid_b}",
                "tag_line": "ZAC" if is_target else "LAS",
                "team_id": 100,
                "role": role,
                "champion": champ_target if is_target else "Ahri",
                "kills": 8 if win_blue else 2,
                "deaths": 2 if win_blue else 6,
                "assists": 7,
                "gold_earned": 14000 if win_blue else 9500,
                "gold_spent": 13000,
                "total_damage": 24000,
                "physical_damage": 18000,
                "magic_damage": 4000,
                "true_damage": 2000,
                "damage_taken": 22000,
                "damage_mitigated": 12000,
                "damage_buildings": 3500,
                "vision_score": 28,
                "wards_placed": 10,
                "wards_killed": 4,
                "control_wards": 3,
                "cs": 190,
                "total_heal": 8000,
                "time_cc": 20,
                "duration_minutes": 30.0,
                "result": win_blue,
                "is_custom": False,
                "queue_id": 420,
                "game_creation": 1700000000000 + m_idx * 100000,
                "first_blood": is_target and win_blue,
            })
            p_rows.append({
                "match_id": mid,
                "participant_id": pid_r,
                "puuid": f"enemy-puuid-{pid_r}",
                "game_name": f"Enemy{pid_r}",
                "tag_line": "LAS",
                "team_id": 200,
                "role": role,
                "champion": "JarvanIV",
                "kills": 3 if win_blue else 7,
                "deaths": 5 if win_blue else 2,
                "assists": 4,
                "gold_earned": 11000 if win_blue else 13500,
                "gold_spent": 10500,
                "total_damage": 16000,
                "physical_damage": 12000,
                "magic_damage": 3000,
                "true_damage": 1000,
                "damage_taken": 20000,
                "damage_mitigated": 10000,
                "damage_buildings": 1500,
                "vision_score": 22,
                "wards_placed": 8,
                "wards_killed": 2,
                "control_wards": 1,
                "cs": 165,
                "total_heal": 5000,
                "time_cc": 15,
                "duration_minutes": 30.0,
                "result": not win_blue,
                "is_custom": False,
                "queue_id": 420,
                "game_creation": 1700000000000 + m_idx * 100000,
                "first_blood": False,
            })

            for minute in [5, 10, 15, 20]:
                t_rows.append({
                    "match_id": mid,
                    "participant_id": pid_b,
                    "timestamp": minute * 60_000,
                    "timestamp_min": float(minute),
                    "total_gold": (minute * 420) if win_blue else (minute * 330),
                    "cs": minute * 6,
                    "xp": minute * 450,
                    "level": min(18, minute),
                    "pos_x": 5000,
                    "pos_y": 5000,
                })
                t_rows.append({
                    "match_id": mid,
                    "participant_id": pid_r,
                    "timestamp": minute * 60_000,
                    "timestamp_min": float(minute),
                    "total_gold": minute * 360,
                    "cs": minute * 5,
                    "xp": minute * 420,
                    "level": min(18, minute),
                    "pos_x": 9000,
                    "pos_y": 9000,
                })

        # Evento de muerte individual del jugador objetivo (pid=2) en early
        e_rows.append({
            "match_id": mid,
            "timestamp": 600_000,
            "timestamp_min": 10.0,
            "event_type": "CHAMPION_KILL",
            "participant_id": 7,
            "victim_id": 2,
            "team_id": 200,
            "victim_team_id": 100,
            "assisting_ids": "",
            "position_x": 7200,
            "position_y": 7100,
        })

    return pd.DataFrame(p_rows), pd.DataFrame(t_rows), pd.DataFrame(e_rows)


def test_filter_player_rows_by_puuid_and_alias():
    df_p, _, _ = _make_sample_matches()
    res = filter_player_rows(df_p, riot_id="OldNick#LAS", puuid="target-puuid")
    assert len(res) == 3
    assert set(res["role"]) == {"JUNGLE"}

    res_alias = filter_player_rows(df_p, riot_id="Other#LAS", historical_names=["Jöta"])
    assert len(res_alias) == 3

    # Multi-PUUID merge across two accounts
    df_multi = df_p.copy()
    df_multi.loc[df_multi["match_id"] == "LA2_1003", "puuid"] = df_multi.loc[
        df_multi["match_id"] == "LA2_1003", "puuid"
    ].replace("target-puuid", "br-puuid")
    res_multi = filter_player_rows(df_multi, puuids=["target-puuid", "br-puuid"])
    assert len(res_multi) == 3


def test_compute_individual_features_and_visuals():
    df_p, df_t, df_e = _make_sample_matches()
    feat = compute_individual_features(
        df_p, df_t, df_e, riot_id="Jöta#ZAC", puuid="target-puuid"
    )
    assert feat["n_matches"] == 3
    assert feat["summary"]["n_games"] == 3
    assert feat["summary"]["wins"] == 2
    assert feat["summary"]["avg_gd15"] != 0
    assert not feat["champion_pool"].empty
    assert set(feat["champion_pool"]["champion"]) == {"Viego", "LeeSin"}
    assert feat["jungle"]["n_jungle_games"] == 3
    assert any(p["pattern_name"] == "EARLY_SOLO_DEATHS" for p in feat["error_patterns"])

    # Verificar que las figuras Plotly se generan sin errores
    fig_map = plot_individual_death_map(feat["events"], feat["player"])
    assert len(fig_map.data) >= 2
    fig_gc = plot_individual_gold_curve(feat["gold_diff"])
    assert len(fig_gc.data) == 2
    fig_evo = plot_impact_evolution(feat["player"])
    assert len(fig_evo.data) >= 1


def test_individual_parquet_roundtrip(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "DATA_PROCESSED_DIR", tmp_path)
    df_p, df_t, df_e = _make_sample_matches()

    client = MatchV5Client("")
    saved_dir = client.save_player_matches_to_local("Jöta#ZAC", df_p, df_t, df_e, puuid="target-puuid")
    assert (saved_dir / "participants.parquet").exists()

    p2, t2, e2, meta = client.load_player_matches_from_local("Jöta#ZAC")
    assert len(p2) == len(df_p)
    assert len(t2) == len(df_t)
    assert len(e2) == len(df_e)
    assert meta["puuid"] == "target-puuid"
    assert player_slug("Jöta#ZAC") == "j_ta__zac"
