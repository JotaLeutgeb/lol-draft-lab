"""
individual.py — Motor analítico y visualizaciones para análisis 100% individual.

Sin dependencias de equipo/grupo (TEAM_PLAYERS) ni de Supabase.
Calcula métricas normalizadas sobre los 10 jugadores de cada partida para
mantener escalas consistentes (0-1 en Impact Score) y luego aísla al
jugador objetivo.
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from scipy import stats

from src.config import LOW_VISION_PER_MIN
from src.features import (
    compute_impact_score,
    compute_kd_density,
    compute_objective_control,
    compute_player_metrics,
    compute_synergy_matrix,
)
from src.visualization import _add_map_background, _apply_base_layout

logger = logging.getLogger(__name__)

# Posiciones aproximadas de torres en Summoner's Rift (para detectar overextension)
_TOWER_POSITIONS = [
    {"x": 1512, "y": 6699, "team": 100},
    {"x": 5048, "y": 10504, "team": 100},
    {"x": 981, "y": 10441, "team": 100},
    {"x": 10504, "y": 1029, "team": 100},
    {"x": 6919, "y": 1483, "team": 100},
    {"x": 5846, "y": 6396, "team": 100},
    {"x": 5048, "y": 4812, "team": 100},
    {"x": 3651, "y": 3696, "team": 100},
    {"x": 13866, "y": 8005, "team": 200},
    {"x": 10481, "y": 13650, "team": 200},
    {"x": 13866, "y": 4505, "team": 200},
    {"x": 8955, "y": 8510, "team": 200},
    {"x": 11134, "y": 11207, "team": 200},
]

_BARON_PIT = {"x": (4500, 6000), "y": (9500, 11500)}
_DRAKE_PIT = {"x": (9000, 10500), "y": (3500, 5000)}


def _extract_kill_conversion(df_events: pd.DataFrame, match_id: str) -> dict[int, float]:
    """Calcula kill_conversion por team_id en una partida sin instanciar BenchmarkManager."""
    if df_events.empty or "match_id" not in df_events.columns:
        return {}
    ev = df_events[df_events["match_id"] == match_id]
    if ev.empty:
        return {}

    ts_col = "timestamp" if "timestamp" in ev.columns else "timestamp_ms"
    if ts_col not in ev.columns:
        return {}

    kills = ev[ev["event_type"] == "CHAMPION_KILL"]
    objectives = ev[ev["event_type"].isin(["ELITE_MONSTER_KILL", "BUILDING_KILL"])]
    scores: dict[int, float] = {}
    for tid in [100, 200]:
        t_kills = kills[kills["team_id"] == tid] if "team_id" in kills.columns else pd.DataFrame()
        if t_kills.empty:
            scores[tid] = 0.0
            continue
        t_objs = objectives[objectives["team_id"] == tid] if "team_id" in objectives.columns else pd.DataFrame()
        converted = 0
        for _, kr in t_kills.iterrows():
            kts = kr[ts_col]
            if not t_objs.empty:
                window = t_objs[(t_objs[ts_col] >= kts) & (t_objs[ts_col] <= kts + 60_000)]
                if not window.empty:
                    converted += 1
        scores[tid] = converted / len(t_kills)
    return scores


def filter_player_rows(
    df_p: pd.DataFrame,
    riot_id: Optional[str] = None,
    puuid: Optional[str] = None,
    puuids: Optional[list[str]] = None,
    historical_names: Optional[list[str]] = None,
    role_filter: Optional[str] = None,
) -> pd.DataFrame:
    """
    Filtra las filas pertenecientes al jugador objetivo (por PUUID/PUUIDs o game_name).
    Opcionalmente filtra por rol ('TOP', 'JUNGLE', 'MID', 'BOT', 'SUPPORT').
    """
    if df_p.empty:
        return df_p.copy()

    mask = pd.Series(False, index=df_p.index)
    target_puuids = {str(p) for p in ([puuid] if puuid else []) + (puuids or []) if p}
    if target_puuids and "puuid" in df_p.columns:
        puuid_mask = df_p["puuid"].astype(str).isin(target_puuids)
        if puuid_mask.any():
            mask = puuid_mask

    if not mask.any() and "game_name" in df_p.columns:
        candidate_names: set[str] = set()
        if riot_id:
            candidate_names.add(riot_id.split("#")[0].strip().lower())
        for n in historical_names or []:
            if n and str(n).strip():
                candidate_names.add(str(n).split("#")[0].strip().lower())
        if candidate_names:
            mask = df_p["game_name"].astype(str).str.strip().str.lower().isin(candidate_names)

    out = df_p[mask].copy()
    if role_filter and role_filter != "Todos" and "role" in out.columns:
        out = out[out["role"].astype(str).str.upper() == role_filter.upper()].copy()

    if "game_creation" in out.columns:
        out = out.sort_values("game_creation", ascending=False)
    elif "match_id" in out.columns:
        out = out.sort_values("match_id", ascending=False)
    return out.reset_index(drop=True)


def compute_individual_gold_diff(
    df_t: pd.DataFrame,
    df_p_pool: pd.DataFrame,
    df_player: pd.DataFrame,
) -> pd.DataFrame:
    """
    Calcula el Gold Diff minuto a minuto del jugador objetivo vs su rival directo de rol.
    Retorna DataFrame por partida con columnas gold_diff_min{m} y series por minuto.
    """
    if df_t.empty or df_player.empty or df_p_pool.empty:
        return pd.DataFrame()

    tl = df_t.copy()
    if "timestamp_min" not in tl.columns:
        ts_col = "timestamp" if "timestamp" in tl.columns else "timestamp_ms"
        if ts_col in tl.columns:
            tl["timestamp_min"] = tl[ts_col] / 60_000.0
        else:
            return pd.DataFrame()

    tl["minute_round"] = tl["timestamp_min"].round().astype(int)
    snapshots = [5, 10, 15, 20, 25]
    rows: list[dict] = []

    for _, prow in df_player.iterrows():
        mid = prow["match_id"]
        pid = int(prow["participant_id"])
        role = str(prow.get("role", "UNKNOWN")).upper()
        my_tid = int(prow.get("team_id", 100))

        match_pool = df_p_pool[df_p_pool["match_id"] == mid]
        opp = match_pool[(match_pool["team_id"] != my_tid) & (match_pool["role"].astype(str).str.upper() == role)]
        if opp.empty:
            # Fallback por orden estándar de participant_id (1-5 vs 6-10)
            opp_pid = pid + 5 if pid <= 5 else pid - 5
            opp = match_pool[match_pool["participant_id"] == opp_pid]
        if opp.empty:
            continue

        rival_pid = int(opp.iloc[0]["participant_id"])
        mtl = tl[tl["match_id"] == mid]
        p_tl = mtl[mtl["participant_id"] == pid].groupby("minute_round")["total_gold"].mean()
        r_tl = mtl[mtl["participant_id"] == rival_pid].groupby("minute_round")["total_gold"].mean()

        if p_tl.empty or r_tl.empty:
            continue

        common_mins = sorted(set(p_tl.index) & set(r_tl.index))
        diff_series = {m: float(p_tl[m] - r_tl[m]) for m in common_mins}

        rec: dict = {
            "match_id": mid,
            "role": role,
            "champion": prow.get("champion", ""),
            "result": bool(prow.get("result", False)),
            "minute_diffs": diff_series,
        }
        for s in snapshots:
            # Buscar minuto exacto o ±1
            val = diff_series.get(s)
            if val is None and common_mins:
                nearest = min(common_mins, key=lambda x: abs(x - s))
                if abs(nearest - s) <= 1:
                    val = diff_series[nearest]
            rec[f"gold_diff_min{s}"] = val
        rows.append(rec)

    return pd.DataFrame(rows)


def compute_individual_summary(df_player: pd.DataFrame, df_gd: Optional[pd.DataFrame] = None) -> dict:
    """Agrega KPIs clave del jugador sobre todas las partidas filtradas."""
    if df_player.empty:
        return {}

    n_games = int(len(df_player))
    wins = int(df_player["result"].sum()) if "result" in df_player.columns else 0
    summary: dict = {
        "n_games": n_games,
        "wins": wins,
        "losses": n_games - wins,
        "win_rate": round(wins / n_games, 4) if n_games else 0.0,
        "primary_role": str(df_player["role"].mode().iloc[0]) if "role" in df_player.columns and not df_player["role"].dropna().empty else "UNKNOWN",
        "avg_duration": round(float(df_player["duration_minutes"].mean()), 1) if "duration_minutes" in df_player.columns else 0.0,
    }

    kpi_cols = [
        "impact_score", "kda", "cs_per_min", "gold_per_min",
        "damage_per_min", "vision_per_min", "kill_participation",
        "kill_conversion", "pilar_combat_efficiency", "pilar_map_pressure",
        "pilar_tactical_utility", "pilar_team_synergy", "control_wards",
    ]
    for col in kpi_cols:
        if col in df_player.columns:
            summary[f"avg_{col}"] = round(float(df_player[col].mean()), 3)

    if df_gd is not None and not df_gd.empty and "gold_diff_min15" in df_gd.columns:
        valid_gd = df_gd["gold_diff_min15"].dropna()
        summary["avg_gd15"] = round(float(valid_gd.mean()), 1) if not valid_gd.empty else 0.0
    else:
        summary["avg_gd15"] = 0.0

    return summary


def compute_champion_pool(df_player: pd.DataFrame) -> pd.DataFrame:
    """Agrega estadísticas por campeón y rol para el jugador."""
    if df_player.empty or "champion" not in df_player.columns:
        return pd.DataFrame()

    agg_map = {
        "match_id": "count",
        "result": "mean",
        "impact_score": "mean",
        "kda": "mean",
        "cs_per_min": "mean",
        "damage_per_min": "mean",
        "vision_per_min": "mean",
        "gold_per_min": "mean",
    }
    agg_map = {k: v for k, v in agg_map.items() if k in df_player.columns}
    group_cols = ["champion", "role"] if "role" in df_player.columns else ["champion"]

    pool = df_player.groupby(group_cols).agg(agg_map).reset_index()
    pool = pool.rename(columns={
        "match_id": "n_games",
        "result": "win_rate",
        "impact_score": "avg_impact",
        "kda": "avg_kda",
        "cs_per_min": "avg_cs_min",
        "damage_per_min": "avg_dpm",
        "vision_per_min": "avg_vision_min",
        "gold_per_min": "avg_gold_min",
    })

    if "impact_score" in df_player.columns:
        cv_df = df_player.groupby(group_cols)["impact_score"].apply(
            lambda s: float(s.std() / s.mean()) if len(s) >= 3 and s.mean() > 0 else 0.5
        ).reset_index(name="cv")
        pool = pool.merge(cv_df, on=group_cols, how="left")
        pool["consistency"] = (1.0 - pool["cv"].clip(0, 1)).round(3)
        pool = pool.drop(columns=["cv"])

    return pool.sort_values(["n_games", "win_rate"], ascending=[False, False]).reset_index(drop=True)


def compute_individual_tempo(df_player: pd.DataFrame, df_gd: pd.DataFrame) -> dict:
    """Calcula métricas individuales de tempo: FB, ventaja @15, throws y comebacks."""
    if df_player.empty:
        return {}

    fb_rate = float(df_player["first_blood"].mean()) if "first_blood" in df_player.columns else 0.0
    wr_with_fb = 0.0
    wr_no_fb = 0.0
    if "first_blood" in df_player.columns and "result" in df_player.columns:
        fb_m = df_player[df_player["first_blood"] == True]
        nfb_m = df_player[df_player["first_blood"] == False]
        wr_with_fb = float(fb_m["result"].mean()) if not fb_m.empty else 0.0
        wr_no_fb = float(nfb_m["result"].mean()) if not nfb_m.empty else 0.0

    wr_ahead_15 = wr_behind_15 = throw_rate = comeback_rate = avg_gd15 = 0.0
    n_throws = 0
    if not df_gd.empty and "gold_diff_min15" in df_gd.columns:
        gd15 = df_gd.dropna(subset=["gold_diff_min15"])
        if not gd15.empty:
            avg_gd15 = float(gd15["gold_diff_min15"].mean())
            ahead = gd15[gd15["gold_diff_min15"] >= 300]
            behind = gd15[gd15["gold_diff_min15"] <= -300]
            if not ahead.empty:
                wr_ahead_15 = float(ahead["result"].mean())
                n_throws = int((~ahead["result"]).sum())
                throw_rate = n_throws / len(ahead)
            if not behind.empty:
                wr_behind_15 = float(behind["result"].mean())
                comeback_rate = wr_behind_15

    # Winrate por duración de partida
    phase_wr = []
    if "duration_minutes" in df_player.columns and "result" in df_player.columns:
        buckets = [
            ("Early (<25m)", df_player["duration_minutes"] < 25),
            ("Mid (25-33m)", (df_player["duration_minutes"] >= 25) & (df_player["duration_minutes"] < 33)),
            ("Late (33m+)", df_player["duration_minutes"] >= 33),
        ]
        for label, m in buckets:
            sub = df_player[m]
            if not sub.empty:
                phase_wr.append({"phase": label, "n": len(sub), "win_rate": float(sub["result"].mean())})

    return {
        "fb_rate": fb_rate,
        "wr_with_fb": wr_with_fb,
        "wr_without_fb": wr_no_fb,
        "avg_gd15": avg_gd15,
        "wr_ahead_15": wr_ahead_15,
        "wr_behind_15": wr_behind_15,
        "throw_rate": throw_rate,
        "n_throws": n_throws,
        "comeback_rate": comeback_rate,
        "phase_wr": phase_wr,
    }


def analyze_individual_trend(df_player: pd.DataFrame) -> dict:
    """Regresión lineal cronológica sobre el impact_score del jugador."""
    if df_player.empty or "impact_score" not in df_player.columns:
        return {"trend": "stable", "slope": 0.0, "insight": "Datos insuficientes."}

    df_chrono = df_player.copy()
    if "game_creation" in df_chrono.columns:
        df_chrono = df_chrono.sort_values("game_creation", ascending=True)
    else:
        df_chrono = df_chrono.iloc[::-1]

    scores = df_chrono["impact_score"].dropna().values
    if len(scores) < 5:
        avg = float(np.mean(scores)) if len(scores) else 0.0
        return {
            "trend": "stable",
            "slope": 0.0,
            "recent_avg": avg,
            "overall_avg": avg,
            "insight": f"Impact Score promedio: {avg:.3f} (se necesitan ≥5 partidas para tendencia).",
        }

    x = np.arange(len(scores))
    slope, _, r_value, _, _ = stats.linregress(x, scores)
    recent_avg = float(np.mean(scores[-min(10, len(scores)):]))
    overall_avg = float(np.mean(scores))

    if slope > 0.005:
        trend = "improving"
        insight = f"📈 Tendencia positiva: Impact Score reciente ({recent_avg:.3f}) supera el promedio histórico ({overall_avg:.3f})."
    elif slope < -0.005:
        trend = "declining"
        insight = f"📉 Tendencia a la baja: Impact Score reciente ({recent_avg:.3f}) por debajo del promedio ({overall_avg:.3f})."
    else:
        trend = "stable"
        insight = f"➡️ Rendimiento estable alrededor de {overall_avg:.3f} de Impact Score."

    return {
        "trend": trend,
        "slope": round(float(slope), 4),
        "r_squared": round(float(r_value ** 2), 3),
        "recent_avg": round(recent_avg, 3),
        "overall_avg": round(overall_avg, 3),
        "insight": insight,
    }


def _in_box(x: float, y: float, box: dict) -> bool:
    return box["x"][0] <= x <= box["x"][1] and box["y"][0] <= y <= box["y"][1]


def detect_individual_error_patterns(
    df_player: pd.DataFrame,
    df_events: pd.DataFrame,
    df_timeline: pd.DataFrame,
    df_bench: Optional[pd.DataFrame] = None,
) -> list[dict]:
    """Detecta patrones de error recurrentes exclusivos del jugador objetivo."""
    if df_player.empty:
        return []

    patterns: list[dict] = []
    n_matches = len(df_player)
    player_pids = df_player.set_index("match_id")["participant_id"].to_dict()
    player_teams = df_player.set_index("match_id")["team_id"].to_dict()

    if not df_events.empty:
        ts_col = "timestamp_min" if "timestamp_min" in df_events.columns else None
        ev = df_events.copy()
        if ts_col is None and "timestamp" in ev.columns:
            ev["timestamp_min"] = ev["timestamp"] / 60_000.0

        solo_matches: set[str] = set()
        gank_matches: set[str] = set()
        overext_matches: set[str] = set()
        obj_throw_matches: set[str] = set()
        solo_count = gank_count = overext_count = obj_throw_count = 0

        for mid, pid in player_pids.items():
            mev = ev[ev["match_id"] == mid]
            deaths = mev[(mev["event_type"] == "CHAMPION_KILL") & (mev["victim_id"] == pid)]
            my_tid = int(player_teams.get(mid, 100))
            ally_towers = [t for t in _TOWER_POSITIONS if t["team"] == my_tid]

            for _, d in deaths.iterrows():
                tmin = float(d.get("timestamp_min", 99))
                assists_raw = str(d.get("assisting_ids", ""))
                assists = [a for a in assists_raw.split(",") if a.strip().isdigit()]
                if tmin < 15.0:
                    if len(assists) == 0:
                        solo_count += 1
                        solo_matches.add(mid)
                    elif len(assists) >= 1:
                        gank_count += 1
                        gank_matches.add(mid)

                px, py = d.get("position_x"), d.get("position_y")
                if pd.notna(px) and pd.notna(py):
                    px, py = float(px), float(py)
                    if ally_towers:
                        min_dist = min(((px - t["x"]) ** 2 + (py - t["y"]) ** 2) ** 0.5 for t in ally_towers)
                        if min_dist > 2500 and tmin >= 10.0:
                            overext_count += 1
                            overext_matches.add(mid)
                    if tmin >= 14.0 and (_in_box(px, py, _BARON_PIT) or _in_box(px, py, _DRAKE_PIT)):
                        enemy_elites = mev[
                            (mev["event_type"] == "ELITE_MONSTER_KILL")
                            & (mev["team_id"] != my_tid)
                            & (mev["timestamp_min"] >= tmin)
                            & (mev["timestamp_min"] <= tmin + 1.0)
                        ]
                        if not enemy_elites.empty:
                            obj_throw_count += 1
                            obj_throw_matches.add(mid)

        if solo_matches:
            pct = len(solo_matches) / n_matches
            patterns.append({
                "pattern_name": "EARLY_SOLO_DEATHS",
                "title": "Muertes 1v1 en Early Game (<15m)",
                "severity": "critical" if pct >= 0.35 else "high",
                "frequency": solo_count,
                "frequency_pct": pct,
                "description": f"{solo_count} muertes en solitario antes del minuto 15 en {len(solo_matches)} partidas ({pct*100:.0f}%).",
                "drill": "Respetar spikes de nivel (lvl 2/3/6) y wave bounce antes de forzar trades 1v1.",
            })

        if gank_matches:
            pct = len(gank_matches) / n_matches
            patterns.append({
                "pattern_name": "GANK_DEATHS",
                "title": "Vulnerabilidad a Ganks Tempranos (<15m)",
                "severity": "critical" if pct >= 0.4 else "high" if pct >= 0.2 else "medium",
                "frequency": gank_count,
                "frequency_pct": pct,
                "description": f"{gank_count} muertes ante ganks/rotaciones antes del minuto 15 ({pct*100:.0f}% de partidas).",
                "drill": "Trackear el primer clear del jungla rival (3:15–3:45) y jugar al lado fuerte del mapa.",
            })

        if obj_throw_matches:
            pct = len(obj_throw_matches) / n_matches
            patterns.append({
                "pattern_name": "OBJECTIVE_THROWS",
                "title": "Muertes en Pits que Ceden Objetivo",
                "severity": "critical",
                "frequency": obj_throw_count,
                "frequency_pct": pct,
                "description": f"{obj_throw_count} muertes cerca de Dragón/Baron seguidas de objetivo para el rival ({pct*100:.0f}%).",
                "drill": "Establecer visión 45–60s antes del objetivo y no facecheckear sin información.",
            })

        if overext_matches and len(overext_matches) / n_matches >= 0.3:
            pct = len(overext_matches) / n_matches
            patterns.append({
                "pattern_name": "OVEREXTENSION",
                "title": "Sobreextensión sin Torre Cercana",
                "severity": "medium",
                "frequency": overext_count,
                "frequency_pct": pct,
                "description": f"{overext_count} muertes lejos de torres aliadas en mid/late ({pct*100:.0f}% de partidas).",
                "drill": "Empujar side lane solo cuando los enemigos visibles estén en el lado opuesto o con TP disponible.",
            })

    # Visión baja
    if "vision_per_min" in df_player.columns:
        low_vis = df_player[df_player["vision_per_min"] < LOW_VISION_PER_MIN]
        role_mode = str(df_player["role"].mode().iloc[0]) if "role" in df_player.columns else "MID"
        bench_vis = None
        if df_bench is not None and not df_bench.empty and "vision_per_min" in df_bench.columns:
            rb = df_bench[df_bench["role"].astype(str).str.upper() == role_mode.upper()]
            if not rb.empty:
                bench_vis = float(rb["vision_per_min"].median())
        if len(low_vis) / n_matches >= 0.4:
            pct = len(low_vis) / n_matches
            ref = f" (Chall {role_mode}: {bench_vis:.2f}/min)" if bench_vis else ""
            patterns.append({
                "pattern_name": "LOW_VISION",
                "title": "Bajo Control de Visión",
                "severity": "high" if pct >= 0.6 else "medium",
                "frequency": len(low_vis),
                "frequency_pct": pct,
                "description": f"Vision/min debajo de {LOW_VISION_PER_MIN} en {len(low_vis)}/{n_matches} partidas{ref}.",
                "drill": "Comprar al menos 1 Control Ward por recall a partir del minuto 8 y usar trinket en cooldown.",
            })

    sev_order = {"critical": 0, "high": 1, "medium": 2}
    patterns.sort(key=lambda p: sev_order.get(p.get("severity", "medium"), 3))
    return patterns


def compute_individual_jungle_metrics(
    df_player: pd.DataFrame,
    df_events: pd.DataFrame,
    df_gd: pd.DataFrame,
) -> dict:
    """Métricas específicas si el jugador tiene partidas en JUNGLE."""
    jg_df = df_player[df_player["role"].astype(str).str.upper() == "JUNGLE"] if "role" in df_player.columns else pd.DataFrame()
    if jg_df.empty:
        return {}

    jg_ids = set(jg_df["match_id"].unique())
    early_kp_count = 0
    obj_part_count = 0
    total_elites = 0

    if not df_events.empty:
        ev = df_events[df_events["match_id"].isin(jg_ids)].copy()
        if "timestamp_min" not in ev.columns and "timestamp" in ev.columns:
            ev["timestamp_min"] = ev["timestamp"] / 60_000.0
        pids = jg_df.set_index("match_id")["participant_id"].to_dict()
        for mid, pid in pids.items():
            mev = ev[ev["match_id"] == mid]
            early_kills = mev[(mev["event_type"] == "CHAMPION_KILL") & (mev["timestamp_min"] < 15.0)]
            for _, kr in early_kills.iterrows():
                assists = [a for a in str(kr.get("assisting_ids", "")).split(",") if a.strip().isdigit()]
                if kr.get("participant_id") == pid or str(pid) in assists:
                    early_kp_count += 1
                    break

            elites = mev[mev["event_type"] == "ELITE_MONSTER_KILL"]
            total_elites += len(elites)
            for _, er in elites.iterrows():
                assists = [a for a in str(er.get("assisting_ids", "")).split(",") if a.strip().isdigit()]
                if er.get("participant_id") == pid or str(pid) in assists:
                    obj_part_count += 1

    jg_gd10 = jg_gd15 = 0.0
    if not df_gd.empty:
        sub_gd = df_gd[df_gd["match_id"].isin(jg_ids)]
        if not sub_gd.empty:
            if "gold_diff_min10" in sub_gd.columns and not sub_gd["gold_diff_min10"].dropna().empty:
                jg_gd10 = float(sub_gd["gold_diff_min10"].dropna().mean())
            if "gold_diff_min15" in sub_gd.columns and not sub_gd["gold_diff_min15"].dropna().empty:
                jg_gd15 = float(sub_gd["gold_diff_min15"].dropna().mean())

    return {
        "n_jungle_games": len(jg_df),
        "early_impact_rate": early_kp_count / len(jg_df),
        "elite_obj_participation": obj_part_count / max(1, total_elites),
        "avg_gd10": jg_gd10,
        "avg_gd15": jg_gd15,
        "avg_cs_min": float(jg_df["cs_per_min"].mean()) if "cs_per_min" in jg_df.columns else 0.0,
    }


def compute_individual_features(
    df_p: pd.DataFrame,
    df_t: pd.DataFrame,
    df_e: pd.DataFrame,
    riot_id: str,
    puuid: Optional[str] = None,
    puuids: Optional[list[str]] = None,
    historical_names: Optional[list[str]] = None,
    role_filter: Optional[str] = None,
    df_bench: Optional[pd.DataFrame] = None,
) -> dict:
    """
    Pipeline completo de análisis individual.
    Normaliza sobre los 10 jugadores de cada partida para preservar escala 0-1
    y luego filtra al jugador objetivo.
    """
    if df_p.empty:
        return {}

    df_player_raw = filter_player_rows(
        df_p, riot_id=riot_id, puuid=puuid, puuids=puuids, historical_names=historical_names, role_filter=role_filter
    )
    if df_player_raw.empty:
        return {"no_player_matches": True}

    valid_mids = set(df_player_raw["match_id"].unique())
    df_pool = df_p[df_p["match_id"].isin(valid_mids)].copy()
    df_t_sub = df_t[df_t["match_id"].isin(valid_mids)].copy() if not df_t.empty else pd.DataFrame()
    df_e_sub = df_e[df_e["match_id"].isin(valid_mids)].copy() if not df_e.empty else pd.DataFrame()

    df_objectives = compute_objective_control(df_e_sub) if not df_e_sub.empty else pd.DataFrame()
    df_pool_metrics = compute_player_metrics(df_pool)
    if "team_id" in df_pool_metrics.columns:
        df_pool_metrics["team_id"] = df_pool_metrics["team_id"].astype(int)

    # Sinergia y kill conversion por partida sobre el pool de 10 jugadores
    syn_rows = []
    for mid in valid_mids:
        mp = df_pool[df_pool["match_id"] == mid]
        me = df_e_sub[df_e_sub["match_id"] == mid] if not df_e_sub.empty else pd.DataFrame()
        if not me.empty and not mp.empty:
            syn = compute_synergy_matrix(me, mp)
            conv = _extract_kill_conversion(me, mid)
            for tid, metrics in syn.items():
                row = dict(metrics)
                row["match_id"] = mid
                row["team_id"] = int(tid)
                row["kill_conversion"] = conv.get(int(tid), 0.0)
                syn_rows.append(row)

    if syn_rows:
        df_syn = pd.DataFrame(syn_rows)
        syn_cols = ["match_id", "team_id", "kill_conversion"] + [c for c in df_syn.columns if c.startswith("synergy")]
        drop_cols = [c for c in syn_cols if c in df_pool_metrics.columns and c not in ("match_id", "team_id")]
        if drop_cols:
            df_pool_metrics = df_pool_metrics.drop(columns=drop_cols)
        df_pool_metrics = df_pool_metrics.merge(df_syn[syn_cols], on=["match_id", "team_id"], how="left").fillna(0)

    if "synergy_score" not in df_pool_metrics.columns or df_pool_metrics["synergy_score"].eq(0).all():
        tk = df_pool_metrics.groupby(["match_id", "team_id"])["kills"].transform("sum").clip(lower=1)
        df_pool_metrics["synergy_score"] = (df_pool_metrics["kills"] + df_pool_metrics["assists"]) / tk

    df_full_impact = compute_impact_score(df_pool_metrics, df_objectives)

    # Extraer filas del jugador con todas sus métricas calculadas
    df_player = filter_player_rows(
        df_full_impact, riot_id=riot_id, puuid=puuid, puuids=puuids, historical_names=historical_names, role_filter=role_filter
    )

    if not df_t_sub.empty:
        df_roles = df_pool[["match_id", "participant_id", "role", "game_name", "team_id"]].drop_duplicates().copy()
        df_roles["participant_id"] = df_roles["participant_id"].astype(int)
        for col in ["role", "game_name", "team_id"]:
            if col in df_t_sub.columns:
                df_t_sub = df_t_sub.drop(columns=[col])
        df_t_sub = df_t_sub.merge(df_roles, on=["match_id", "participant_id"], how="left")

    df_gd = compute_individual_gold_diff(df_t_sub, df_pool, df_player)
    summary = compute_individual_summary(df_player, df_gd)
    champ_pool = compute_champion_pool(df_player)
    tempo = compute_individual_tempo(df_player, df_gd)
    trend = analyze_individual_trend(df_player)
    error_patterns = detect_individual_error_patterns(df_player, df_e_sub, df_t_sub, df_bench)
    jungle = compute_individual_jungle_metrics(df_player, df_e_sub, df_gd)
    kill_matrix, death_matrix = compute_kd_density(df_e_sub, df_player) if not df_e_sub.empty else (pd.DataFrame(), pd.DataFrame())

    return {
        "participants_pool": df_full_impact,
        "player": df_player,
        "summary": summary,
        "champion_pool": champ_pool,
        "timeline": df_t_sub,
        "events": df_e_sub,
        "objectives": df_objectives,
        "gold_diff": df_gd,
        "tempo": tempo,
        "trend": trend,
        "error_patterns": error_patterns,
        "jungle": jungle,
        "kill_matrix": kill_matrix,
        "death_matrix": death_matrix,
        "n_matches": len(valid_mids),
    }


# ─────────────────────────────────────────────────────────────────────
# VISUALIZACIONES INDIVIDUALES
# ─────────────────────────────────────────────────────────────────────

def plot_individual_death_map(
    df_events: pd.DataFrame,
    df_player: pd.DataFrame,
    phase_filter: str = "Todas",
    mode: str = "deaths",
) -> go.Figure:
    """Mapa de muertes o kills exclusivo del jugador objetivo sobre Summoner's Rift."""
    fig = go.Figure()
    if df_events.empty or df_player.empty:
        fig.add_annotation(text="Sin eventos espaciales disponibles", showarrow=False)
        return _apply_base_layout(fig, "Mapa de Posicionamiento Individual")

    ev = df_events.copy()
    if "timestamp_min" not in ev.columns:
        ts_col = "timestamp" if "timestamp" in ev.columns else "timestamp_ms"
        if ts_col in ev.columns:
            ev["timestamp_min"] = ev[ts_col] / 60_000.0
    ev = ev.rename(columns={"position_x": "x", "position_y": "y"})

    pids = df_player.set_index("match_id")["participant_id"].to_dict()
    champs = df_player.set_index("match_id")["champion"].to_dict() if "champion" in df_player.columns else {}

    kills_ev = ev[(ev["event_type"] == "CHAMPION_KILL") & ev["x"].notna() & ev["y"].notna()].copy()
    kills_ev["target_pid"] = kills_ev["match_id"].map(pids)
    kills_ev = kills_ev[kills_ev["target_pid"].notna()]

    if mode == "kills":
        sub = kills_ev[kills_ev["participant_id"] == kills_ev["target_pid"]].copy()
        colorscale, point_color, label = "Greens", "#4ADE80", "Kills Individuales"
    else:
        sub = kills_ev[kills_ev["victim_id"] == kills_ev["target_pid"]].copy()
        colorscale, point_color, label = "Reds", "#F43F5E", "Muertes Individuales"

    if phase_filter == "Early (<15m)":
        sub = sub[sub["timestamp_min"] < 15.0]
    elif phase_filter == "Mid/Late (15m+)":
        sub = sub[sub["timestamp_min"] >= 15.0]

    if sub.empty:
        fig = _add_map_background(fig, opacity=0.7)
        fig.add_annotation(text=f"Sin {label.lower()} en este filtro", showarrow=False, font=dict(color="#E2E8F0"))
        fig.update_layout(title=f"<b>{label.upper()}</b>", height=520, margin=dict(l=0, r=0, t=40, b=0))
        return fig

    fig.add_trace(go.Histogram2dContour(
        x=sub["x"], y=sub["y"],
        colorscale=colorscale, showscale=False,
        nbinsx=35, nbinsy=35, contours=dict(showlines=False),
        opacity=0.55, hoverinfo="skip",
    ))
    fig.add_trace(go.Scatter(
        x=sub["x"], y=sub["y"],
        mode="markers",
        marker=dict(size=10, color=point_color, symbol="x" if mode == "deaths" else "circle",
                    line=dict(width=1.2, color="white"), opacity=0.9),
        text=sub.apply(
            lambda r: f"{champs.get(r['match_id'], '')} · Min {int(r.get('timestamp_min', 0))}",
            axis=1,
        ),
        hoverinfo="text",
        name=label,
    ))
    fig = _add_map_background(fig, opacity=0.72)
    fig.update_layout(
        title=f"<b>{label.upper()}</b> ({len(sub)} eventos)",
        height=520, margin=dict(l=0, r=0, t=42, b=0), showlegend=False,
    )
    return fig


def plot_individual_gold_curve(df_gd: pd.DataFrame) -> go.Figure:
    """Curva promedio de diferencia de oro vs rival directo (Victorias vs Derrotas)."""
    fig = go.Figure()
    if df_gd.empty or "minute_diffs" not in df_gd.columns:
        fig.add_annotation(text="Sin datos de timeline suficientes", showarrow=False)
        return _apply_base_layout(fig, "Diferencia de Oro vs Rival Directo")

    for is_win, label, color, fill in [
        (True, "Victorias", "#4ADE80", "rgba(74,222,128,0.14)"),
        (False, "Derrotas", "#F87171", "rgba(248,113,113,0.14)"),
    ]:
        sub = df_gd[df_gd["result"] == is_win]
        if sub.empty:
            continue
        by_min: dict[int, list[float]] = {}
        for d in sub["minute_diffs"]:
            if not isinstance(d, dict):
                continue
            for m, val in d.items():
                if int(m) <= 40:
                    by_min.setdefault(int(m), []).append(float(val))
        if not by_min:
            continue
        mins = sorted(by_min.keys())
        avgs = [float(np.mean(by_min[m])) for m in mins]
        fig.add_trace(go.Scatter(
            x=mins, y=avgs, mode="lines", name=f"{label} ({len(sub)}p)",
            line=dict(color=color, width=3), fill="tozeroy", fillcolor=fill,
            hovertemplate="Min %{x}: %{y:+.0f} oro<extra></extra>",
        ))

    fig.add_hline(y=0, line_dash="dash", line_color="rgba(255,255,255,0.4)", line_width=1)
    fig = _apply_base_layout(fig, "Ventaja de Oro Promedio vs Rival Directo")
    fig.update_layout(xaxis_title="Minuto", yaxis_title="Gold Diff", hovermode="x unified", height=380)
    return fig


def plot_impact_evolution(df_player: pd.DataFrame) -> go.Figure:
    """Evolución cronológica del Impact Score partida a partida."""
    fig = go.Figure()
    if df_player.empty or "impact_score" not in df_player.columns:
        return _apply_base_layout(fig, "Evolución de Impact Score")

    df_c = df_player.copy()
    if "game_creation" in df_c.columns:
        df_c = df_c.sort_values("game_creation", ascending=True)
    else:
        df_c = df_c.iloc[::-1]
    df_c = df_c.reset_index(drop=True)

    x_idx = list(range(1, len(df_c) + 1))
    scores = df_c["impact_score"].astype(float).tolist()
    colors = ["#4ADE80" if bool(r) else "#F87171" for r in df_c["result"]]
    hover = [
        f"Partida #{i}: {r.get('champion', '')} ({'WIN' if r.get('result') else 'LOSS'})<br>Impact: {r.get('impact_score', 0):.3f} | KDA: {r.get('kda', 0):.2f}"
        for i, (_, r) in enumerate(df_c.iterrows(), start=1)
    ]

    fig.add_trace(go.Scatter(
        x=x_idx, y=scores, mode="lines+markers",
        line=dict(color="#60A5FA", width=2.5),
        marker=dict(size=10, color=colors, line=dict(width=1.2, color="#0B0E14")),
        text=hover, hoverinfo="text", name="Impact Score",
    ))

    if len(scores) >= 3:
        rolling = pd.Series(scores).rolling(window=min(5, len(scores)), min_periods=1).mean().tolist()
        fig.add_trace(go.Scatter(
            x=x_idx, y=rolling, mode="lines",
            line=dict(color="#FBBF24", width=2, dash="dot"),
            name="Media móvil (5p)",
        ))

    fig = _apply_base_layout(fig, "Evolución de Impact Score (Verde = Victoria, Rojo = Derrota)")
    fig.update_layout(xaxis_title="Partida (cronológico)", yaxis_title="Impact Score", yaxis_range=[0, 1.05], height=360)
    return fig
