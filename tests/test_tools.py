"""
test_tools.py — Regression tests para Herramientas (Draft Lab & Build Lab).
"""

from __future__ import annotations

import pickle
import sys
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.build_engine import BuildEngine
from src.draft_engine import DraftAnalysisResult, DraftEngine, DraftState


def test_cached_draft_query_survives_module_reload_pickling():
    """Simula @st.cache_resource reteniendo DraftEngine mientras src.draft_engine se recarga."""
    import src.draft_engine as de_old

    engine = de_old.DraftEngine()
    assert engine.load()

    # Simular recarga de módulo en Streamlit Cloud
    orig_mod = sys.modules.pop("src.draft_engine", None)
    try:
        import src.draft_engine as de_new
        from src.ui.draft_tab import _cached_draft_query, _deserialize_draft_result

        _cached_draft_query.clear()
        leagues_key = tuple(sorted(engine.available_leagues()))
        patches_key = tuple(engine.available_patches()[:1])
        blue_items = (("TOP", "Aatrox"), ("JUNGLE", None), ("MID", None), ("BOT", None), ("SUPPORT", None))
        red_items = (("TOP", None), ("JUNGLE", None), ("MID", None), ("BOT", None), ("SUPPORT", None))

        payload = _cached_draft_query(
            engine,
            blue_items,
            red_items,
            (None, None, None, None, None),
            (None, None, None, None, None),
            "blue",
            leagues_key,
            patches_key,
        )

        assert isinstance(payload, dict)
        pickled = pickle.dumps(payload)
        assert len(pickled) > 0

        result = _deserialize_draft_result(payload)
        assert isinstance(result, de_new.DraftAnalysisResult)
        assert result.n_matching_games > 0
        assert result.wr_compo_completa is None
    finally:
        if orig_mod is not None:
            sys.modules["src.draft_engine"] = orig_mod


def test_wr_compo_completa_only_when_all_five_roles_filled():
    engine = DraftEngine()
    assert engine.load()
    leagues = engine.available_leagues()
    patches = engine.available_patches()[:1]

    # Draft parcial (1 pick) -> wr_compo_completa debe ser None
    partial = DraftState(
        blue_picks={"TOP": "Aatrox", "JUNGLE": None, "MID": None, "BOT": None, "SUPPORT": None}
    )
    res_partial = engine.query(partial, "blue", leagues, patch=patches)
    assert res_partial.wr_compo_completa is None

    # Draft completo en our_side (5 picks) -> float cuando hay partidas
    full = DraftState(
        blue_picks={
            "TOP": "Aatrox",
            "JUNGLE": "Vi",
            "MID": "Azir",
            "BOT": "Jinx",
            "SUPPORT": "Thresh",
        }
    )
    res_full = engine.query(full, "blue", leagues, patch=patches)
    if res_full.n_matching_games > 0:
        assert isinstance(res_full.wr_compo_completa, float)


def test_draft_lab_apptest_select_champion():
    at = AppTest.from_file("app.py", default_timeout=30)
    at.run()
    assert not at.exception

    sb_top = [s for s in at.selectbox if "blue_TOP" in (s.key or "")][0]
    at2 = sb_top.set_value("Aatrox").run()
    assert not at2.exception

    metrics = {m.label: m.value for m in at2.metric}
    assert int(metrics["Partidas similares"]) > 0
    assert metrics["WR compo completa"] == "—"


def _run_build_lab_with_sample_data():
    import pandas as pd
    from src.build_engine import BuildEngine
    from src.ui.build_lab_tab import render_build_lab

    be = BuildEngine()
    be.core_items = {"Eclipse", "Sundered Sky"}
    be.boot_items = {"Plated Steelcaps"}
    be._df = pd.DataFrame([
        {
            "champion": "Aatrox",
            "role": "TOP",
            "league": "LCK",
            "patch": "16.22",
            "result": True,
            "build": [
                {"name": "Eclipse", "minute": 11},
                {"name": "Plated Steelcaps", "minute": 14},
                {"name": "Sundered Sky", "minute": 21},
            ],
            "ally_top": "Aatrox",
            "ally_jungle": "Vi",
            "ally_mid": "Ahri",
            "ally_bot": "Jinx",
            "ally_support": "Thresh",
            "enemy_top": "KSante",
            "enemy_jungle": "LeeSin",
            "enemy_mid": "Azir",
            "enemy_bot": "KaiSa",
            "enemy_support": "Rell",
        },
        {
            "champion": "Ahri",
            "role": "MID",
            "league": "LCK",
            "patch": "16.22",
            "result": True,
            "build": [
                {"name": "Eclipse", "minute": 11},
                {"name": "Plated Steelcaps", "minute": 14},
                {"name": "Sundered Sky", "minute": 21},
            ],
            "ally_top": "Aatrox",
            "ally_jungle": "Vi",
            "ally_mid": "Ahri",
            "ally_bot": "Jinx",
            "ally_support": "Thresh",
            "enemy_top": "KSante",
            "enemy_jungle": "LeeSin",
            "enemy_mid": "Azir",
            "enemy_bot": "KaiSa",
            "enemy_support": "Rell",
        },
    ])
    render_build_lab(be, "15.24.1")


def test_build_lab_switching_champion_to_selected_ally_does_not_crash():
    at = AppTest.from_function(_run_build_lab_with_sample_data, default_timeout=20)
    at.run()
    assert not at.exception

    at.selectbox[0].set_value("Aatrox").run()
    assert not at.exception

    at.multiselect[2].select("Ahri").run()
    assert not at.exception

    # Cambiar el campeón principal a Ahri cuando Ahri estaba seleccionada como aliado
    at.selectbox[0].set_value("Ahri").run()
    assert not at.exception


def test_build_engine_parquet_ndarray_roundtrip_and_patch_sorting(tmp_path):
    """Parquet deserializa list<struct> como numpy.ndarray; BuildEngine debe procesarlo y ordenar patches."""
    parquet_path = tmp_path / "pro_builds.parquet"
    df_raw = pd.DataFrame([
        {
            "golgg_game_id": "1",
            "league": "LCK",
            "patch": "16.9",
            "role": "JUNGLE",
            "champion": "KhaZix",
            "result": True,
            "build": [
                {"name": "Eclipse", "minute": 11},
                {"name": "Plated Steelcaps", "minute": 13},
            ],
            "ally_top": "Aatrox",
            "ally_jungle": "",
            "ally_mid": "VelKoz",
            "ally_bot": "Jinx",
            "ally_support": "RenataGlasc",
            "enemy_top": "KSante",
            "enemy_jungle": "Vi",
            "enemy_mid": "Azir",
            "enemy_bot": "KaiSa",
            "enemy_support": "Rell",
        },
        {
            "golgg_game_id": "2",
            "league": "WLDs",
            "patch": "16.20",
            "role": "JUNGLE",
            "champion": "Kha'Zix",
            "result": False,
            "build": [
                {"name": "Eclipse", "minute": 12},
                {"name": "Plated Steelcaps", "minute": 14},
            ],
            "ally_top": "Aatrox",
            "ally_jungle": "",
            "ally_mid": "VelKoz",
            "ally_bot": "Jinx",
            "ally_support": "RenataGlasc",
            "enemy_top": "KSante",
            "enemy_jungle": "Vi",
            "enemy_mid": "Azir",
            "enemy_bot": "KaiSa",
            "enemy_support": "Rell",
        },
    ])
    df_raw.to_parquet(parquet_path, index=False)

    be = BuildEngine(parquet_path=parquet_path)
    be.core_items = {"Eclipse"}
    be.boot_items = {"Plated Steelcaps"}
    assert be.load()
    assert be.available_patches() == ["16.20", "16.9"]
    assert "Khazix" in be.available_champions()

    res = be.query_champion("Khazix", ["LCK", "WLDs"])
    assert res.n_games == 2
    assert len(res.builds) == 1
    assert res.builds[0].core_items[0].name == "Eclipse"
    assert res.builds[0].boot_item is not None
    assert res.builds[0].boot_item.name == "Plated Steelcaps"


def test_build_engine_real_pro_builds_parquet():
    real_parquet = Path("data/processed/pro_builds/pro_builds.parquet")
    if not real_parquet.exists():
        pytest.skip("pro_builds.parquet no presente")

    be = BuildEngine(parquet_path=real_parquet)
    assert be.load()
    assert len(be.available_leagues()) >= 1
    res = be.query_champion("Aatrox", be.available_leagues())
    assert res.n_games > 0
    assert len(res.builds) > 0
