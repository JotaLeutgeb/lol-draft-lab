"""
app.py — Challenger Protocol (Modo 100% Individual)
Sistema de análisis de rendimiento individual para LoL + Draft Lab & Build Lab.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import requests
import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

# Configuración de rutas
sys.path.insert(0, str(Path(__file__).parent))
load_dotenv()

from src import config
from src.data_loader import MatchV5Client, PLATFORM_TO_REGION, list_local_players, player_slug
from src.individual import (
    compute_individual_features,
    plot_impact_evolution,
    plot_individual_death_map,
    plot_individual_gold_curve,
)
from src.visualization import (
    plot_ghost_radar,
    plot_individual_timeline,
    plot_player_gold_diff,
)
from src.ui.styles import inject_css
from src.ui.components import (
    render_alert_card,
    render_insight_card,
    render_kpi_card,
    render_match_card,
    render_war_room_header,
)
from src.ui.charts import build_density_heatmap

from src.draft_engine import DraftEngine
from src.ui.draft_tab import render_draft_tab
from src.build_engine import BuildEngine
from src.ui.build_lab_tab import render_build_lab

# ─────────────────────────────────────────────────────────────────────
# PAGE CONFIG
# ─────────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Challenger Protocol · Individual",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)
logging.basicConfig(level=logging.WARNING)
inject_css()

if "ddragon_version" not in st.session_state:
    st.session_state.ddragon_version = config.get_latest_ddragon_version()
dd_ver = st.session_state.ddragon_version


# ─────────────────────────────────────────────────────────────────────
# HELPERS & CACHED LOADERS
# ─────────────────────────────────────────────────────────────────────
def _get_riot_api_key() -> str:
    session_key = st.session_state.get("session_riot_api_key", "").strip()
    if session_key:
        return session_key
    env_key = os.environ.get("RIOT_API_KEY", "").strip()
    if env_key and not env_key.startswith("RGAPI-xxx"):
        return env_key
    try:
        sec_key = str(st.secrets.get("RIOT_API_KEY", "")).strip()
        if sec_key and not sec_key.startswith("RGAPI-xxx"):
            return sec_key
    except Exception:
        pass
    return ""


@st.cache_data(ttl=3600, show_spinner="Cargando benchmarks...")
def load_benchmarks(region: str, patch: str) -> pd.DataFrame:
    loader = MatchV5Client("")
    return loader.get_benchmarks_from_supabase(region, patch)


@st.cache_resource(show_spinner="Cargando base de drafts pro...")
def load_draft_engine_v2() -> DraftEngine:
    engine = DraftEngine()
    engine.load()
    return engine


@st.cache_resource(show_spinner="Cargando base de builds pro...")
def load_build_engine() -> BuildEngine:
    engine = BuildEngine()
    engine.load()
    return engine


@st.cache_data(ttl=3600, show_spinner="Buscando partida...")
def load_single_match(match_id: str, platform: str, api_key: str):
    loader = MatchV5Client(api_key=api_key, platform=platform)
    return loader.load_single_match_by_id(match_id)


@st.cache_data(show_spinner="Procesando analítica individual...")
def cached_individual_features(
    cache_key: str,
    df_p: pd.DataFrame,
    df_t: pd.DataFrame,
    df_e: pd.DataFrame,
    riot_id: str,
    puuid: str | None,
    puuids: tuple[str, ...],
    historical_names: tuple[str, ...],
    role_filter: str | None,
    df_bench: pd.DataFrame,
) -> dict:
    return compute_individual_features(
        df_p=df_p,
        df_t=df_t,
        df_e=df_e,
        riot_id=riot_id,
        puuid=puuid,
        puuids=list(puuids),
        historical_names=list(historical_names),
        role_filter=role_filter,
        df_bench=df_bench,
    )


def _init_state():
    defaults = {
        "ind_loaded": False,
        "ind_riot_id": "Wü Wei#jjjjj",
        "ind_puuid": None,
        "ind_puuids": (),
        "ind_platform": config.RIOT_PLATFORM,
        "ind_aliases": tuple(config.PLAYER_HISTORICAL_NAMES),
        "df_p": pd.DataFrame(),
        "df_t": pd.DataFrame(),
        "df_e": pd.DataFrame(),
        "ind_history_page": 0,
        "ind_selected_match_id": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


_init_state()


def _champ_icon_url(champ: str) -> str:
    return f"https://ddragon.leagueoflegends.com/cdn/{dd_ver}/img/champion/{champ}.png"


def _bench_delta_text(val: float, df_bench: pd.DataFrame, role: str, col: str) -> str | None:
    if df_bench.empty or col not in df_bench.columns:
        return None
    rb = df_bench[df_bench["role"].astype(str).str.upper() == str(role).upper()]
    if rb.empty:
        return None
    med = rb[col].median()
    if pd.isna(med) or med <= 0:
        return None
    pct = (val / med - 1.0) * 100.0
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.1f}% vs Chall"


# ─────────────────────────────────────────────────────────────────────
# SIDEBAR — 100% INDIVIDUAL
# ─────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("## ⚡ Challenger Protocol")
    st.caption("Modo Análisis Individual (sin grupo)")
    st.markdown("---")

    patch = ".".join(dd_ver.split(".")[:2]) if "." in dd_ver else "16.24"
    df_bench = load_benchmarks("GLOBAL", patch)
    if not df_bench.empty:
        st.success(f"Benchmarks Challenger activos ({patch})", icon="🏆")

    account_modes = [
        "🔀 Ambas cuentas (Wü Wei + Joao caçador)",
        "Wü Wei#jjjjj (LAS)",
        "Joao caçador#selva (BR)",
        "✏️ Otro Riot ID",
    ]
    selected_mode = st.selectbox("👤 Cuenta a analizar", options=account_modes, index=0, key="ind_account_mode")
    is_combined_mode = selected_mode.startswith("🔀")

    local_players = list_local_players()
    saved_map = {p["riot_id"]: p for p in local_players}

    if is_combined_mode:
        target_label = "Wü Wei + Joao caçador"
        riot_id_input = target_label
        platform_input = "la2"
        aliases_tuple = tuple(config.PLAYER_HISTORICAL_NAMES)
        accounts_to_fetch = [(a["riot_id"], a["platform"]) for a in config.PLAYER_ACCOUNTS]
        st.caption("Combina partidas de **Wü Wei#jjjjj** (LAS) + **Joao caçador#selva** (BR) en un solo perfil.")
    elif selected_mode == "Wü Wei#jjjjj (LAS)":
        riot_id_input = "Wü Wei#jjjjj"
        platform_input = "la2"
        aliases_tuple = tuple(config.PLAYER_HISTORICAL_NAMES)
        accounts_to_fetch = [(riot_id_input, platform_input)]
    elif selected_mode == "Joao caçador#selva (BR)":
        riot_id_input = "Joao caçador#selva"
        platform_input = "br1"
        aliases_tuple = tuple(config.PLAYER_HISTORICAL_NAMES)
        accounts_to_fetch = [(riot_id_input, platform_input)]
    else:
        if local_players:
            saved_labels = [f"{p['riot_id']} ({p['n_matches']}p)" for p in local_players]
            sel_saved = st.selectbox(
                "📂 Perfiles guardados localmente",
                options=["(Ingresar nuevo Riot ID)"] + saved_labels,
                index=0,
                key="saved_profile_pick",
            )
            if sel_saved != "(Ingresar nuevo Riot ID)":
                picked = local_players[saved_labels.index(sel_saved)]
                default_riot_id = picked["riot_id"]
                default_platform = picked.get("platform", config.RIOT_PLATFORM)
                default_aliases = ", ".join(picked.get("historical_names", []))
            else:
                default_riot_id = ""
                default_platform = config.RIOT_PLATFORM
                default_aliases = ""
        else:
            default_riot_id = ""
            default_platform = config.RIOT_PLATFORM
            default_aliases = ""

        riot_id_input = st.text_input(
            "Riot ID",
            value=default_riot_id,
            placeholder="GameName#TAG",
            help="Analiza cualquier jugador individual (sin requerir equipo ni partidas juntos).",
        ).strip()

        platforms = list(PLATFORM_TO_REGION.keys())
        plat_idx = platforms.index(default_platform) if default_platform in platforms else 0
        platform_input = st.selectbox("🌎 Servidor", options=platforms, index=plat_idx)

        aliases_raw = st.text_input(
            "🏷️ Nicks anteriores (opcional)",
            value=default_aliases,
            placeholder="NickViejo1, NickViejo2",
            help="Útil si el jugador cambió de nombre recientemente.",
        )
        aliases_tuple = tuple(a.strip() for a in aliases_raw.split(",") if a.strip())
        accounts_to_fetch = [(riot_id_input, platform_input)]

    st.markdown("---")
    st.markdown("**Fuente de datos**")

    api_key = _get_riot_api_key()
    if not api_key:
        session_input_key = st.text_input(
            "🔑 RIOT_API_KEY (solo esta sesión)",
            type="password",
            placeholder="RGAPI-...",
            help="No se guarda en disco ni en GitHub; solo vive en tu sesión actual.",
        )
        if session_input_key:
            st.session_state.session_riot_api_key = session_input_key.strip()
            api_key = st.session_state.session_riot_api_key

    if api_key:
        st.success("Riot API Key lista", icon="✅")
    else:
        st.info("Sin RIOT_API_KEY (puedes usar Caché Local o Herramientas).", icon="ℹ️")

    has_local_for_player = False
    if riot_id_input and (is_combined_mode or "#" in riot_id_input):
        has_local_for_player = (
            config.DATA_PROCESSED_DIR / "players" / player_slug(riot_id_input) / "participants.parquet"
        ).exists()

    source_options = ["🌐 Riot API (en vivo)", "📁 Caché Local (Parquet)"]
    default_src_idx = 1 if has_local_for_player else 0
    data_source = st.radio("Cargar desde:", options=source_options, index=default_src_idx, horizontal=True)

    if data_source.startswith("📁"):
        load_local_btn = st.button(
            "📁 Cargar historial local",
            type="primary",
            disabled=not has_local_for_player,
            width="stretch",
        )
        if not has_local_for_player:
            st.caption("No hay caché local para esta selección todavía. Descárgalo una vez con Riot API.")
        if load_local_btn:
            client = MatchV5Client("", platform=platform_input)
            dp, dt, de, meta = client.load_player_matches_from_local(riot_id_input)
            if not dp.empty:
                st.session_state.df_p = dp
                st.session_state.df_t = dt
                st.session_state.df_e = de
                st.session_state.ind_riot_id = meta.get("riot_id", riot_id_input)
                st.session_state.ind_puuid = meta.get("puuid") or None
                st.session_state.ind_puuids = tuple(meta.get("puuids", []))
                st.session_state.ind_platform = meta.get("platform", platform_input)
                st.session_state.ind_aliases = tuple(meta.get("historical_names", [])) or aliases_tuple
                st.session_state.ind_loaded = True
                st.session_state.ind_selected_match_id = None
                st.success(f"¡{dp['match_id'].nunique()} partidas cargadas localmente!")
                st.rerun()
            else:
                st.warning("El caché local de esta selección está vacío.")
    else:
        n_matches = st.slider("Partidas por cuenta", 5, 100, 20, disabled=not bool(api_key))
        c1, c2 = st.columns(2)
        q_solo = c1.checkbox("Ranked Solo", value=True, disabled=not bool(api_key))
        q_flex = c1.checkbox("Flex", value=False, disabled=not bool(api_key))
        q_draft = c2.checkbox("Normal Draft", value=False, disabled=not bool(api_key))
        q_all = c2.checkbox("Todas", value=False, disabled=not bool(api_key))

        selected_queues: list[int] | None = None
        if not q_all:
            qs = []
            if q_solo: qs.append(420)
            if q_flex: qs.append(440)
            if q_draft: qs.append(400)
            selected_queues = qs or None

        can_fetch = bool(api_key) and (is_combined_mode or "#" in riot_id_input)
        fetch_btn = st.button(
            "🔄 Descargar y analizar",
            type="primary",
            disabled=not can_fetch,
            width="stretch",
        )
        if fetch_btn:
            try:
                client = MatchV5Client(api_key=api_key, platform=platform_input)
                with st.spinner(f"Descargando partidas de {riot_id_input}..."):
                    if is_combined_mode:
                        dp, dt, de, puuids_found = client.load_multi_player_matches(
                            accounts=accounts_to_fetch, count_per_account=n_matches, queues=selected_queues
                        )
                        puuid_single = puuids_found[0] if puuids_found else None
                    else:
                        dp, dt, de, puuid_single = client.load_player_matches(
                            riot_id=riot_id_input, count=n_matches, queues=selected_queues
                        )
                        puuids_found = [puuid_single] if puuid_single else []
                if not dp.empty:
                    client.save_player_matches_to_local(
                        riot_id=riot_id_input,
                        df_p=dp, df_t=dt, df_e=de,
                        puuid=puuid_single,
                        puuids=puuids_found,
                        historical_names=list(aliases_tuple),
                    )
                    st.session_state.df_p = dp
                    st.session_state.df_t = dt
                    st.session_state.df_e = de
                    st.session_state.ind_riot_id = riot_id_input
                    st.session_state.ind_puuid = puuid_single
                    st.session_state.ind_puuids = tuple(puuids_found)
                    st.session_state.ind_platform = platform_input
                    st.session_state.ind_aliases = aliases_tuple
                    st.session_state.ind_loaded = True
                    st.session_state.ind_selected_match_id = None
                    st.success(f"¡{dp['match_id'].nunique()} partidas descargadas y guardadas localmente!")
                    st.rerun()
                else:
                    st.warning("No se encontraron partidas con los filtros seleccionados.")
            except Exception as e:
                st.error(f"Error consultando Riot API: {e}")

    # Filtros en vivo sobre los datos cargados
    role_filter = "Todos"
    queue_filter = "Todas"
    if st.session_state.ind_loaded and not st.session_state.df_p.empty:
        st.markdown("---")
        st.markdown("**Filtros de análisis**")
        role_filter = st.selectbox(
            "Rol jugado",
            options=["Todos", "TOP", "JUNGLE", "MID", "BOT", "SUPPORT"],
            index=0,
        )
        if "queue_id" in st.session_state.df_p.columns:
            queue_filter = st.selectbox(
                "Tipo de cola",
                options=["Todas", "Ranked Solo (420)", "Flex (440)", "Normal / Custom"],
                index=0,
            )


# ─────────────────────────────────────────────────────────────────────
# COMPUTE INDIVIDUAL FEATURES
# ─────────────────────────────────────────────────────────────────────
features: dict = {}
if st.session_state.ind_loaded and not st.session_state.df_p.empty:
    df_p_in = st.session_state.df_p.copy()
    if queue_filter != "Todas" and "queue_id" in df_p_in.columns:
        if queue_filter.startswith("Ranked Solo"):
            valid_q = df_p_in[df_p_in["queue_id"] == 420]["match_id"].unique()
        elif queue_filter.startswith("Flex"):
            valid_q = df_p_in[df_p_in["queue_id"] == 440]["match_id"].unique()
        else:
            valid_q = df_p_in[~df_p_in["queue_id"].isin([420, 440])]["match_id"].unique()
        df_p_in = df_p_in[df_p_in["match_id"].isin(valid_q)]

    mids_list = sorted(df_p_in["match_id"].unique().tolist()) if not df_p_in.empty else []
    cache_raw = f"{st.session_state.ind_riot_id}|{role_filter}|{queue_filter}|{mids_list}"
    cache_key = "ind_" + hashlib.md5(cache_raw.encode()).hexdigest()[:12]

    features = cached_individual_features(
        cache_key=cache_key,
        df_p=df_p_in,
        df_t=st.session_state.df_t,
        df_e=st.session_state.df_e,
        riot_id=st.session_state.ind_riot_id,
        puuid=st.session_state.ind_puuid,
        puuids=st.session_state.ind_puuids,
        historical_names=st.session_state.ind_aliases,
        role_filter=role_filter,
        df_bench=df_bench,
    )


# ─────────────────────────────────────────────────────────────────────
# TABS — ANÁLISIS INDIVIDUAL + HERRAMIENTAS
# ─────────────────────────────────────────────────────────────────────
tab_overview, tab_tempo, tab_map, tab_patterns, tab_matches, tab_tools = st.tabs([
    "👤 Resumen Individual",
    "📈 Tempo & Evolución",
    "🗺️ Mapa & Posicionamiento",
    "🧠 Patrones & Mejora",
    "🎮 Por Partida",
    "🔧 Herramientas",
])

# ── TAB 1: RESUMEN INDIVIDUAL ─────────────────────────────────────────
with tab_overview:
    if not features:
        st.info(
            "👈 Ingresá un **Riot ID** (`GameName#TAG`) o cargá un perfil local en el sidebar para analizar su rendimiento individual. "
            "También podés usar **Draft Lab** y **Build Lab** en la pestaña **🔧 Herramientas**.",
            icon="👤",
        )
    elif features.get("no_player_matches"):
        st.warning("No se encontraron partidas que coincidan con el jugador y filtros seleccionados.")
    else:
        summary = features["summary"]
        df_player = features["player"]
        primary_role = summary.get("primary_role", "MID")
        n_games = summary.get("n_games", 0)
        wr = summary.get("win_rate", 0.0)

        render_war_room_header(
            team_name=st.session_state.ind_riot_id,
            status=f"{primary_role} · {n_games} PARTIDAS · {wr*100:.0f}% WR",
        )

        # Alertas individuales prioritarias
        alerts = [p for p in features.get("error_patterns", []) if p["severity"] in ("critical", "high")]
        if alerts:
            a_cols = st.columns(min(len(alerts), 3))
            for idx, al in enumerate(alerts[:3]):
                with a_cols[idx]:
                    render_alert_card(
                        al["title"],
                        al["description"],
                        icon="🔴" if al["severity"] == "critical" else "🟠",
                        severity="critical" if al["severity"] == "critical" else "warning",
                        loss_rate=al.get("frequency_pct", 0.0),
                    )
            st.markdown("<br>", unsafe_allow_html=True)

        # KPIs en 2 filas
        k1, k2, k3, k4 = st.columns(4)
        with k1:
            render_kpi_card("WIN RATE", f"{wr*100:.1f}%", f"{summary.get('wins', 0)}W - {summary.get('losses', 0)}L")
        with k2:
            imp = summary.get("avg_impact_score", 0.0)
            render_kpi_card("IMPACT SCORE", f"{imp:.3f}", _bench_delta_text(imp, df_bench, primary_role, "impact_score"))
        with k3:
            kda = summary.get("avg_kda", 0.0)
            render_kpi_card("KDA PROMEDIO", f"{kda:.2f}", _bench_delta_text(kda, df_bench, primary_role, "kda"))
        with k4:
            gd15 = summary.get("avg_gd15", 0.0)
            render_kpi_card("GD @ 15", f"{gd15:+.0f}", "VS RIVAL DIRECTO")

        k5, k6, k7, k8 = st.columns(4)
        with k5:
            cs_m = summary.get("avg_cs_per_min", 0.0)
            render_kpi_card("CS / MIN", f"{cs_m:.2f}", _bench_delta_text(cs_m, df_bench, primary_role, "cs_per_min"))
        with k6:
            dpm = summary.get("avg_damage_per_min", 0.0)
            render_kpi_card("DAÑO / MIN", f"{dpm:.0f}", _bench_delta_text(dpm, df_bench, primary_role, "damage_per_min"))
        with k7:
            vis = summary.get("avg_vision_per_min", 0.0)
            render_kpi_card("VISIÓN / MIN", f"{vis:.2f}", _bench_delta_text(vis, df_bench, primary_role, "vision_per_min"))
        with k8:
            kp = summary.get("avg_kill_participation", 0.0)
            render_kpi_card("KILL PART.", f"{kp*100:.1f}%", _bench_delta_text(kp, df_bench, primary_role, "kill_participation"))

        st.markdown("<br>", unsafe_allow_html=True)
        col_radar, col_pool = st.columns([2, 3])

        with col_radar:
            st.markdown('<div class="cp-table-header">🎯 Radar 4 Pilares Individual</div>', unsafe_allow_html=True)
            pillar_keys = [
                "pilar_combat_efficiency",
                "pilar_map_pressure",
                "pilar_tactical_utility",
                "pilar_team_synergy",
            ]
            player_pillars = {m: summary.get(f"avg_{m}", 0.0) for m in pillar_keys}
            role_bench = df_bench[df_bench["role"].astype(str).str.upper() == primary_role.upper()] if not df_bench.empty else pd.DataFrame()
            if not role_bench.empty:
                avg_b = role_bench.mean(numeric_only=True)
                perc = {m: {"p50": float(avg_b[m]) if m in avg_b.index and pd.notna(avg_b[m]) else 0.5} for m in pillar_keys}
            else:
                perc = {m: {"p50": 0.5} for m in pillar_keys}

            fig_radar = plot_ghost_radar(player_pillars, perc, st.session_state.ind_riot_id.split("#")[0], primary_role)
            st.plotly_chart(fig_radar, width="stretch", key="ind_ghost_radar")

        with col_pool:
            st.markdown('<div class="cp-table-header">🏆 Champion Pool Individual</div>', unsafe_allow_html=True)
            pool = features.get("champion_pool", pd.DataFrame())
            if pool.empty:
                st.info("Sin datos suficientes de campeones.")
            else:
                html = '<table class="cp-scoreboard"><thead><tr style="text-align:left;">'
                html += '<th class="cp-sb-cell cp-table-header">CAMPEÓN</th>'
                html += '<th class="cp-sb-cell cp-table-header" style="text-align:center;">PARTIDAS</th>'
                html += '<th class="cp-sb-cell cp-table-header" style="text-align:center;">WIN RATE</th>'
                html += '<th class="cp-sb-cell cp-table-header" style="text-align:center;">KDA</th>'
                html += '<th class="cp-sb-cell cp-table-header" style="text-align:center;">CS/MIN</th>'
                html += '<th class="cp-sb-cell cp-table-header" style="text-align:center;">IMPACTO</th></tr></thead><tbody>'
                for _, row in pool.head(12).iterrows():
                    ch = row["champion"]
                    rl = row.get("role", "")
                    wr_c = float(row.get("win_rate", 0)) * 100
                    wr_cls = "gap-positive" if wr_c >= 50 else "gap-negative"
                    html += (
                        f'<tr class="cp-sb-row">'
                        f'<td class="cp-sb-cell"><div style="display:flex;align-items:center;gap:10px;">'
                        f'<img src="{_champ_icon_url(ch)}" style="width:36px;height:36px;border-radius:6px;border:1px solid rgba(255,255,255,0.2);">'
                        f'<div><div class="cp-sb-name" style="font-size:16px;">{ch}</div>'
                        f'<div class="cp-sb-role" style="font-size:11px;">{rl}</div></div></div></td>'
                        f'<td class="cp-sb-cell" style="text-align:center;font-weight:700;">{int(row["n_games"])}</td>'
                        f'<td class="cp-sb-cell" style="text-align:center;"><span class="cp-sb-gap {wr_cls}">{wr_c:.0f}%</span></td>'
                        f'<td class="cp-sb-cell" style="text-align:center;">{row.get("avg_kda", 0):.2f}</td>'
                        f'<td class="cp-sb-cell" style="text-align:center;">{row.get("avg_cs_min", 0):.1f}</td>'
                        f'<td class="cp-sb-cell" style="text-align:center;">{row.get("avg_impact", 0):.3f}</td>'
                        f'</tr>'
                    )
                html += '</tbody></table>'
                st.markdown(html, unsafe_allow_html=True)

# ── TAB 2: TEMPO & EVOLUCIÓN ──────────────────────────────────────────
with tab_tempo:
    if not features or features.get("no_player_matches"):
        st.info("Cargá un jugador en el sidebar para ver su evolución y curva de oro.", icon="📈")
    else:
        trend = features.get("trend", {})
        render_insight_card("Tendencia Reciente", trend.get("insight", ""), "info")
        st.markdown("<br>", unsafe_allow_html=True)

        st.plotly_chart(plot_impact_evolution(features["player"]), width="stretch", key="ind_impact_evo")

        tempo = features.get("tempo", {})
        if tempo:
            st.markdown('<div class="cp-table-header">⏱️ Tempo Individual</div>', unsafe_allow_html=True)
            t1, t2, t3, t4, t5 = st.columns(5)
            with t1:
                render_kpi_card("FB PART.", f"{tempo.get('fb_rate', 0)*100:.0f}%", "FIRST BLOOD")
            with t2:
                render_kpi_card("WR CON FB", f"{tempo.get('wr_with_fb', 0)*100:.0f}%", "VENTAJA TEMPRANA")
            with t3:
                render_kpi_card("WR ADELANTE @15", f"{tempo.get('wr_ahead_15', 0)*100:.0f}%", "CIERRE DE PARTIDA")
            with t4:
                render_kpi_card("THROW RATE", f"{tempo.get('throw_rate', 0)*100:.0f}%", f"{tempo.get('n_throws', 0)} THROWS")
            with t5:
                render_kpi_card("COMEBACK RATE", f"{tempo.get('comeback_rate', 0)*100:.0f}%", "REMONTADAS")

        st.markdown("<br>", unsafe_allow_html=True)
        col_gd, col_phase = st.columns([3, 2])
        with col_gd:
            st.plotly_chart(plot_individual_gold_curve(features["gold_diff"]), width="stretch", key="ind_gold_curve")
        with col_phase:
            phase_wr = tempo.get("phase_wr", [])
            if phase_wr:
                df_pw = pd.DataFrame(phase_wr)
                df_pw["WR %"] = (df_pw["win_rate"] * 100).round(1)
                fig_pw = px.bar(
                    df_pw,
                    x="phase",
                    y="WR %",
                    text=df_pw.apply(lambda r: f"{r['WR %']:.0f}% ({int(r['n'])}p)", axis=1),
                    color="WR %",
                    color_continuous_scale=["#EF4444", "#FBBF24", "#4ADE80"],
                    range_color=[0, 100],
                    title="Win Rate según Duración de Partida",
                )
                fig_pw.update_layout(
                    template="plotly_dark",
                    paper_bgcolor="#1E2030",
                    plot_bgcolor="#1E2030",
                    height=380,
                    coloraxis_showscale=False,
                    yaxis_range=[0, 110],
                )
                st.plotly_chart(fig_pw, width="stretch", key="ind_phase_wr")
            else:
                st.info("Sin datos de duración.")

# ── TAB 3: MAPA & POSICIONAMIENTO ─────────────────────────────────────
with tab_map:
    if not features or features.get("no_player_matches"):
        st.info("Cargá un jugador en el sidebar para ver su mapa de calor individual.", icon="🗺️")
    else:
        c_mode, c_phase = st.columns(2)
        with c_mode:
            map_mode = st.radio("Eventos a mostrar:", ["Muertes", "Kills"], horizontal=True, key="ind_map_mode")
        with c_phase:
            phase_sel = st.radio("Fase:", ["Todas", "Early (<15m)", "Mid/Late (15m+)"], horizontal=True, key="ind_map_phase")

        fig_map = plot_individual_death_map(
            features["events"],
            features["player"],
            phase_filter=phase_sel,
            mode="kills" if map_mode == "Kills" else "deaths",
        )
        st.plotly_chart(fig_map, width="stretch", key="ind_spatial_map")

        jg = features.get("jungle", {})
        if jg:
            st.markdown("---")
            st.markdown(f'<div class="cp-table-header">🌲 Métricas Específicas de Jungla ({jg["n_jungle_games"]} partidas)</div>', unsafe_allow_html=True)
            j1, j2, j3, j4, j5 = st.columns(5)
            with j1: render_kpi_card("IMPACTO EARLY", f"{jg['early_impact_rate']*100:.0f}%", "KILLS/ASSISTS <15M")
            with j2: render_kpi_card("PART. ÉPICOS", f"{jg['elite_obj_participation']*100:.0f}%", "DRAGÓN / BARON")
            with j3: render_kpi_card("GD @ 10", f"{jg['avg_gd10']:+.0f}", "VS JUNGLA RIVAL")
            with j4: render_kpi_card("GD @ 15", f"{jg['avg_gd15']:+.0f}", "VS JUNGLA RIVAL")
            with j5: render_kpi_card("CS / MIN", f"{jg['avg_cs_min']:.1f}", "FARM JUNGLA")

# ── TAB 4: PATRONES & MEJORA ──────────────────────────────────────────
with tab_patterns:
    if not features or features.get("no_player_matches"):
        st.info("Cargá un jugador en el sidebar para detectar patrones de error individuales.", icon="🧠")
    else:
        st.subheader("🧠 Diagnóstico de Patrones Individuales")
        patterns = features.get("error_patterns", [])
        if not patterns:
            st.success("✅ No se detectaron patrones críticos recurrentes en las partidas analizadas.")
        else:
            for pat in patterns:
                body = f"{pat['description']}<br><br><b>🎯 Drill recomendado:</b> {pat.get('drill', '')}"
                sev_map = {"critical": "critical", "high": "warning", "medium": "info"}
                render_insight_card(pat["title"], body, sev_map.get(pat["severity"], "info"))
                st.markdown("<br>", unsafe_allow_html=True)

        km = features.get("kill_matrix", pd.DataFrame())
        dm = features.get("death_matrix", pd.DataFrame())
        if not km.empty or not dm.empty:
            st.markdown("---")
            st.subheader("⚔️ Actividad Minuto a Minuto (Individual)")
            c_k, c_d = st.columns(2)
            with c_k:
                if not km.empty:
                    st.plotly_chart(build_density_heatmap(km, "Minutos donde conseguís Kills", "Greens"), width="stretch", key="ind_kill_dens")
            with c_d:
                if not dm.empty:
                    st.plotly_chart(build_density_heatmap(dm, "Minutos donde sufrís Muertes", "Reds"), width="stretch", key="ind_death_dens")

# ── TAB 5: POR PARTIDA ────────────────────────────────────────────────
with tab_matches:
    if not features or features.get("no_player_matches"):
        st.info("Cargá un jugador en el sidebar para explorar sus partidas.", icon="🎮")
    else:
        df_player = features["player"]
        m_ids = df_player["match_id"].tolist()
        st.markdown("### 🎮 Historial de Partidas")

        items_per_page = 5
        page = st.session_state.ind_history_page
        max_page = max(0, (len(m_ids) - 1) // items_per_page)
        if page > max_page:
            page = max_page
            st.session_state.ind_history_page = page
        display_ids = m_ids[page * items_per_page : (page + 1) * items_per_page]
        sel_mid = st.session_state.ind_selected_match_id

        components.html("""
        <script>
        if (!window.parent.window.matchCardListenerAttached) {
            window.parent.document.addEventListener('click', function(e) {
                let card = e.target.closest('div[id^="match_card_"]');
                if (card) {
                    let match_id = card.id.replace('match_card_', '');
                    let btns = window.parent.document.querySelectorAll('[data-testid="stButton"] button');
                    for (let b of btns) {
                        if (b.innerText.includes(match_id + '_HIDDEN')) {
                            b.click();
                            break;
                        }
                    }
                }
            });
            window.parent.window.matchCardListenerAttached = true;
        }
        </script>
        """, height=0)

        st.markdown("""<style>
        div.element-container:has(div[id^="match_card_"]) + div.element-container {
            position: absolute !important;
            opacity: 0 !important;
            pointer-events: none !important;
            height: 0px !important;
            overflow: hidden !important;
        }
        </style>""", unsafe_allow_html=True)

        c_left, c_cards, c_right = st.columns([0.5, 9, 0.5])
        with c_left:
            st.markdown("<br><br>", unsafe_allow_html=True)
            if st.button("◀", disabled=(page == 0), key="ind_prev_hist"):
                st.session_state.ind_history_page -= 1
                st.rerun()
        with c_cards:
            cols = st.columns(items_per_page)
            for idx, mid in enumerate(display_ids):
                mrow = df_player[df_player["match_id"] == mid].iloc[0]
                champ = str(mrow.get("champion", "Unknown"))
                res_str = "Win" if bool(mrow.get("result", False)) else "Loss"
                dur_min = float(mrow.get("duration_minutes", 0))
                dur_str = f"{int(dur_min)}:{int((dur_min % 1)*60):02d} · {int(mrow.get('kills', 0))}/{int(mrow.get('deaths', 0))}/{int(mrow.get('assists', 0))}"
                with cols[idx]:
                    render_match_card(mid, [champ], res_str, dur_str, is_selected=(mid == sel_mid))
                    if st.button(f"{mid}_HIDDEN", key=f"ind_btn_match_{mid}"):
                        st.session_state.ind_selected_match_id = mid
                        st.rerun()
        with c_right:
            st.markdown("<br><br>", unsafe_allow_html=True)
            if st.button("▶", disabled=(page == max_page), key="ind_next_hist"):
                st.session_state.ind_history_page += 1
                st.rerun()

        if not sel_mid or sel_mid not in m_ids:
            st.info("👆 Seleccioná una partida arriba para ver su análisis individual completo.")
        else:
            if st.button("⬅️ Cerrar Partida", key="ind_close_match"):
                st.session_state.ind_selected_match_id = None
                st.rerun()

            mrow = df_player[df_player["match_id"] == sel_mid].iloc[0]
            champ = str(mrow.get("champion", "Unknown"))
            role = str(mrow.get("role", "UNKNOWN"))
            my_tid = int(mrow.get("team_id", 100))
            my_pid = int(mrow.get("participant_id", 1))
            res_bool = bool(mrow.get("result", False))

            st.markdown(
                f'<div style="background:rgba(59,130,246,0.08);border:1px solid rgba(59,130,246,0.25);'
                f'border-radius:14px;padding:16px 24px;margin:16px 0;display:flex;gap:20px;align-items:center;">'
                f'<img src="{_champ_icon_url(champ)}" style="width:68px;height:68px;border-radius:10px;border:2px solid #3B82F6;">'
                f'<div><div style="font-size:22px;font-weight:800;color:#FFF;">{champ} ({role}) · '
                f'<span style="color:{"#4ADE80" if res_bool else "#F87171"};">{"VICTORIA" if res_bool else "DERROTA"}</span></div>'
                f'<div style="font-size:14px;color:#94A3B8;">{int(mrow.get("kills",0))}/{int(mrow.get("deaths",0))}/{int(mrow.get("assists",0))} '
                f'· {sel_mid}</div></div></div>',
                unsafe_allow_html=True,
            )

            mc1, mc2, mc3, mc4, mc5 = st.columns(5)
            with mc1: render_kpi_card("IMPACT", f"{mrow.get('impact_score', 0):.3f}", _bench_delta_text(float(mrow.get('impact_score', 0)), df_bench, role, "impact_score"))
            with mc2: render_kpi_card("KDA", f"{mrow.get('kda', 0):.2f}", _bench_delta_text(float(mrow.get('kda', 0)), df_bench, role, "kda"))
            with mc3: render_kpi_card("CS / MIN", f"{mrow.get('cs_per_min', 0):.1f}", _bench_delta_text(float(mrow.get('cs_per_min', 0)), df_bench, role, "cs_per_min"))
            with mc4: render_kpi_card("DPM", f"{mrow.get('damage_per_min', 0):.0f}", _bench_delta_text(float(mrow.get('damage_per_min', 0)), df_bench, role, "damage_per_min"))
            with mc5: render_kpi_card("VS / MIN", f"{mrow.get('vision_per_min', 0):.2f}", _bench_delta_text(float(mrow.get('vision_per_min', 0)), df_bench, role, "vision_per_min"))

            df_match_t = features["timeline"][features["timeline"]["match_id"] == sel_mid] if not features["timeline"].empty else pd.DataFrame()
            df_match_e = features["events"][features["events"]["match_id"] == sel_mid] if not features["events"].empty else pd.DataFrame()

            col_left, col_right = st.columns(2)
            with col_left:
                if not df_match_t.empty:
                    st.plotly_chart(plot_player_gold_diff(df_match_t, role, my_tid), width="stretch", key=f"ind_m_gold_{sel_mid}")
                else:
                    st.info("Timeline no disponible para esta partida.")
                if not df_match_e.empty:
                    st.plotly_chart(plot_individual_timeline(df_match_e, my_pid), width="stretch", key=f"ind_m_ev_{sel_mid}")
            with col_right:
                st.plotly_chart(
                    plot_individual_death_map(df_match_e, df_player[df_player["match_id"] == sel_mid], mode="deaths"),
                    width="stretch",
                    key=f"ind_m_map_{sel_mid}",
                )

            # Tabla de los 10 jugadores de la partida destacando al jugador analizado
            st.markdown("#### 📋 Lobby de la Partida")
            df_lobby = features["participants_pool"]
            df_lobby = df_lobby[df_lobby["match_id"] == sel_mid].copy()
            if not df_lobby.empty:
                df_lobby["Tú"] = df_lobby["participant_id"].apply(lambda p: "⭐" if int(p) == my_pid else "")
                df_lobby["K/D/A"] = df_lobby.apply(lambda r: f"{int(r['kills'])}/{int(r['deaths'])}/{int(r['assists'])}", axis=1)
                cols_show = [c for c in ["Tú", "team_id", "role", "game_name", "champion", "K/D/A", "cs_per_min", "damage_per_min", "vision_per_min", "impact_score"] if c in df_lobby.columns]
                st.dataframe(df_lobby[cols_show].sort_values(["team_id", "role"]), width="stretch", hide_index=True)

# ── TAB 6: HERRAMIENTAS ───────────────────────────────────────────────
with tab_tools:
    tool_draft, tool_builds = st.tabs(["🎯 Draft Lab", "🛠️ Build Lab"])
    with tool_draft:
        draft_engine = load_draft_engine_v2()
        render_draft_tab(draft_engine, dd_ver)
    with tool_builds:
        build_engine = load_build_engine()
        render_build_lab(build_engine, dd_ver)
