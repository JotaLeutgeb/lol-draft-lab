"""
draft_engine.py — Motor de consulta de drafts profesionales.

Carga el Parquet generado por sync_pro_drafts.py y responde
queries de análisis de draft dado un estado parcial.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────
# CONSTANTES
# ─────────────────────────────────────────────────────────────────────

ROLE_ORDER = ["TOP", "JUNGLE", "MID", "BOT", "SUPPORT"]
ROLE_COLS  = {
    "blue": ["blue_top", "blue_jg", "blue_mid", "blue_bot", "blue_sup"],
    "red":  ["red_top",  "red_jg",  "red_mid",  "red_bot",  "red_sup"],
}
ROLE_TO_COL = {
    "blue": {r: c for r, c in zip(ROLE_ORDER, ROLE_COLS["blue"])},
    "red":  {r: c for r, c in zip(ROLE_ORDER, ROLE_COLS["red"])},
}

BAN_COLS = {
    "blue": ["blue_ban1", "blue_ban2", "blue_ban3", "blue_ban4", "blue_ban5"],
    "red":  ["red_ban1",  "red_ban2",  "red_ban3",  "red_ban4",  "red_ban5"],
}

SEQ_PICK_COLS = {
    "blue": ["blue_pick1", "blue_pick2", "blue_pick3", "blue_pick4", "blue_pick5"],
    "red":  ["red_pick1",  "red_pick2",  "red_pick3",  "red_pick4",  "red_pick5"],
}

DEFAULT_PARQUET = Path("data/processed/pro_drafts/pro_drafts.parquet")

# ─────────────────────────────────────────────────────────────────────
# DATA STRUCTURES
# ─────────────────────────────────────────────────────────────────────

@dataclass
class DraftState:
    """Estado actual del simulador de draft."""
    # Picks por lado y rol (None = vacío)
    blue_picks: dict[str, Optional[str]] = field(
        default_factory=lambda: {r: None for r in ROLE_ORDER}
    )
    red_picks: dict[str, Optional[str]] = field(
        default_factory=lambda: {r: None for r in ROLE_ORDER}
    )
    # Bans: fase 1 (3 por lado) + fase 2 (2 por lado)
    blue_bans: list[Optional[str]] = field(default_factory=lambda: [None] * 5)
    red_bans:  list[Optional[str]] = field(default_factory=lambda: [None] * 5)

    def all_known_champs(self) -> set[str]:
        """Todos los campeones ya asignados (cualquier lado)."""
        picks = (
            list(self.blue_picks.values()) +
            list(self.red_picks.values()) +
            self.blue_bans + self.red_bans
        )
        return {c for c in picks if c}

    def known_picks(self, side: str) -> dict[str, str]:
        """Picks ya asignados para un lado."""
        source = self.blue_picks if side == "blue" else self.red_picks
        return {role: champ for role, champ in source.items() if champ}

    def empty_roles(self, side: str) -> list[str]:
        """Roles sin pick para un lado."""
        source = self.blue_picks if side == "blue" else self.red_picks
        return [role for role, champ in source.items() if not champ]


@dataclass
class PickSuggestion:
    champion: str
    role: str
    win_rate: float
    n_games: int
    leagues: dict[str, int]   # {"LCK": 12, "LEC": 5, ...}


@dataclass
class CounterSuggestion:
    """Qué pickeo el lado contrario en situaciones similares."""
    champion: str
    role: str
    win_rate: float           # Win rate del lado que pickeó este champ
    n_games: int
    leagues: dict[str, int]


@dataclass
class DraftAnalysisResult:
    # Para el panel "Respuestas Pro" (qué pickeó el rival agrupado por rol)
    counter_picks: dict[str, list[CounterSuggestion]]  # role → [sugerencias]
    # Para el panel "Next Picks" (mis líneas vacías)
    next_picks: dict[str, list[PickSuggestion]]        # role → [sugerencias]
    # Meta
    n_matching_games: int
    wr_compo_completa: Optional[float]           # Si el draft está completo
    leagues_distribution: dict[str, int]
    patches_found: list[str]



# ─────────────────────────────────────────────────────────────────────
# NORMALIZACIÓN DE NOMBRES
# ─────────────────────────────────────────────────────────────────────

# Alias → nombre canónico (OE y Leaguepedia a veces difieren)
CHAMP_ALIASES: dict[str, str] = {
    "Nunu & Willump": "Nunu",
    "Nunu &Willump": "Nunu",
    "Wukong": "MonkeyKing",
    "Renata Glasc": "Renata",
    "RenataGlasc": "Renata",
    "Cho'Gath": "Chogath",
    "Kha'Zix": "Khazix",
    "KhaZix": "Khazix",
    "Kog'Maw": "KogMaw",
    "Kai'Sa": "Kaisa",
    "Bel'Veth": "Belveth",
    "K'Sante": "KSante",
    "Vel'Koz": "Velkoz",
    "VelKoz": "Velkoz",
    "Rek'Sai": "RekSai",
    "LeBlanc": "Leblanc",
    "Jarvan IV": "JarvanIV",
    "Dr. Mundo": "DrMundo",
    "Dr.Mundo": "DrMundo",
    "Miss Fortune": "MissFortune",
    "Twisted Fate": "TwistedFate",
    "Lee Sin": "LeeSin",
    "Master Yi": "MasterYi",
    "Tahm Kench": "TahmKench",
    "Xin Zhao": "XinZhao",
    "Aurelion Sol": "AurelionSol",
}


def normalize_champ(name: str) -> str:
    if not name:
        return name
    name = str(name).strip()
    return CHAMP_ALIASES.get(name, name)


# ─────────────────────────────────────────────────────────────────────
# MOTOR
# ─────────────────────────────────────────────────────────────────────

class DraftEngine:
    def __init__(self, parquet_path: Path | str = DEFAULT_PARQUET):
        self.parquet_path = Path(parquet_path)
        self._df: Optional[pd.DataFrame] = None

    def load(self) -> bool:
        """Carga y normaliza el Parquet. Retorna True si hay datos."""
        if not self.parquet_path.exists():
            logger.warning(f"No se encontró {self.parquet_path}. Ejecuta sync_pro_drafts.py primero.")
            self._df = pd.DataFrame()
            return False

        df = pd.read_parquet(self.parquet_path)

        # Normalizar nombres de campeones y precomputar columnas lowercase + blind/counter
        champ_cols = (
            ROLE_COLS["blue"] + ROLE_COLS["red"] +
            BAN_COLS["blue"] + BAN_COLS["red"] +
            SEQ_PICK_COLS["blue"] + SEQ_PICK_COLS["red"]
        )
        for col in champ_cols:
            if col in df.columns:
                s = df[col].where(df[col].notna(), None)
                s = s.map(lambda x: normalize_champ(x) if x is not None else None)
                df[col] = s
                df[f"_lc_{col}"] = s.str.lower() if hasattr(s, "str") else None

        df["_lc_winner"] = df["winner"].astype(str).str.lower() if "winner" in df.columns else ""
        self._precompute_pick_order_cols(df)

        self._df = df
        logger.info(
            f"DraftEngine cargado: {len(df)} partidas | "
            f"Ligas: {df['league'].value_counts().to_dict()} | "
            f"Patches: {sorted(df['patch'].unique())}"
        )
        return True

    def _precompute_pick_order_cols(self, df: pd.DataFrame) -> None:
        """Precomputa turnos (1..10) y flags Blind/Counter por (side, role) una sola vez."""
        blue_turns = {1: 1, 2: 4, 3: 5, 4: 8, 5: 9}
        red_turns = {1: 2, 2: 3, 3: 6, 4: 7, 5: 10}
        turn_maps = {"blue": blue_turns, "red": red_turns}

        for side in ("blue", "red"):
            seq_cols = [f"_lc_{side}_pick{i}" for i in range(1, 6)]
            tmap = turn_maps[side]
            for role in ROLE_ORDER:
                rc = f"_lc_{ROLE_TO_COL[side][role]}"
                turn_s = pd.Series(pd.NA, index=df.index, dtype="Int64")
                if rc in df.columns:
                    for i, sc in enumerate(seq_cols, start=1):
                        if sc in df.columns:
                            hit = turn_s.isna() & df[rc].notna() & (df[rc] == df[sc])
                            turn_s = turn_s.mask(hit, tmap[i])
                df[f"_turn_{side}_{role}"] = turn_s

        for role in ROLE_ORDER:
            tb = df[f"_turn_blue_{role}"]
            tr = df[f"_turn_red_{role}"]
            both = tb.notna() & tr.notna()
            df[f"_is_counter_blue_{role}"] = (both & (tb > tr)).fillna(False)
            df[f"_is_counter_red_{role}"] = (both & (tr > tb)).fillna(False)

    @property
    def df(self) -> pd.DataFrame:
        if self._df is None:
            self.load()
        return self._df  # type: ignore

    def is_ready(self) -> bool:
        return self._df is not None and not self._df.empty

    def available_patches(self) -> list[str]:
        if not self.is_ready():
            return []
        def _patch_key(p: str) -> tuple[int, int]:
            try:
                parts = str(p).split(".")
                return (int(parts[0]), int(parts[1]))
            except Exception:
                return (0, 0)
        return sorted(self.df["patch"].dropna().unique(), key=_patch_key, reverse=True)

    def available_leagues(self) -> list[str]:
        if not self.is_ready():
            return []
        return sorted(self.df["league"].unique())

    # ─────────────────────────────────────────────────────────────────
    # FILTRADO
    # ─────────────────────────────────────────────────────────────────

    def _filter_base(
        self,
        leagues:    list[str],
        patches:    list[str] | None,
        patch_tolerance: int = 1,
    ) -> pd.DataFrame:
        """
        Filtra el dataframe base por ligas y patches sin copiar innecesariamente toda la tabla.
        """
        df = self.df
        mask = pd.Series(True, index=df.index)

        if leagues:
            mask &= df["league"].isin(leagues)

        if patches:
            target_patches = set()
            for p in patches:
                res = _expand_patch_range(p, patch_tolerance)
                if res:
                    target_patches.update(res)
            mask &= df["patch"].isin(target_patches)

        return df[mask]

    def predict_timeline_picks(
        self,
        state: DraftState,
        first_pick_side: str,
        leagues: list[str],
        patch: Optional[list[str]] = None,
        patch_tolerance: int = 2,
    ) -> list[dict]:
        """
        Calcula las predicciones probabilísticas de ROL/LÍNEA para los 10 slots
        del timeline de selección pro basados en la base de datos histórica.
        """
        if not self.is_ready():
            return []

        # 1. Filtro base de ligas y parches
        patches_list = [patch] if isinstance(patch, str) else patch
        df_base = self._filter_base(leagues, patches_list, patch_tolerance)
        if df_base.empty:
            return []

        # 2. Obtener picks activos por bando (con su rol asignado)
        blue_active = [(r, c) for r, c in state.blue_picks.items() if c]
        red_active = [(r, c) for r, c in state.red_picks.items() if c]

        # 3. Filtrar el dataframe para que coincida con los campeones asignados hasta ahora (Side-agnóstico dentro de cada lado)
        mask_matched = pd.Series(True, index=df_base.index)
        for _r, champ in blue_active:
            c_low = champ.lower()
            m_side = pd.Series(False, index=df_base.index)
            for col_p in SEQ_PICK_COLS["blue"]:
                lc = f"_lc_{col_p}"
                if lc in df_base.columns:
                    m_side |= (df_base[lc] == c_low)
            mask_matched &= m_side

        for _r, champ in red_active:
            c_low = champ.lower()
            m_side = pd.Series(False, index=df_base.index)
            for col_p in SEQ_PICK_COLS["red"]:
                lc = f"_lc_{col_p}"
                if lc in df_base.columns:
                    m_side |= (df_base[lc] == c_low)
            mask_matched &= m_side

        df_matched = df_base[mask_matched]
        if len(df_matched) < 3:
            df_matched = df_base

        # Definir secuencia cronológica de slots según quién tiene First Pick
        if first_pick_side == "blue":
            sequence = [
                {"slot": "blue_pick1", "side": "blue", "num": 1},
                {"slot": "red_pick1",  "side": "red",  "num": 1},
                {"slot": "red_pick2",  "side": "red",  "num": 2},
                {"slot": "blue_pick2", "side": "blue", "num": 2},
                {"slot": "blue_pick3", "side": "blue", "num": 3},
                {"slot": "red_pick3",  "side": "red",  "num": 3},
                {"slot": "red_pick4",  "side": "red",  "num": 4},
                {"slot": "blue_pick4", "side": "blue", "num": 4},
                {"slot": "blue_pick5", "side": "blue", "num": 5},
                {"slot": "red_pick5",  "side": "red",  "num": 5},
            ]
        else:
            sequence = [
                {"slot": "red_pick1",  "side": "red",  "num": 1},
                {"slot": "blue_pick1", "side": "blue", "num": 1},
                {"slot": "blue_pick2", "side": "blue", "num": 2},
                {"slot": "red_pick2",  "side": "red",  "num": 2},
                {"slot": "red_pick3",  "side": "red",  "num": 3},
                {"slot": "blue_pick3", "side": "blue", "num": 3},
                {"slot": "blue_pick4", "side": "blue", "num": 4},
                {"slot": "red_pick4",  "side": "red",  "num": 4},
                {"slot": "red_pick5",  "side": "red",  "num": 5},
                {"slot": "blue_pick5", "side": "blue", "num": 5},
            ]

        timeline_results = []
        for step in sequence:
            side = step["side"]
            col = step["slot"]
            slot_num = step["num"]
            active_list = blue_active if side == "blue" else red_active
            
            if slot_num <= len(active_list):
                # Slot ya elegido: mostrar el campeón real fijado
                role_name, champ = active_list[slot_num - 1]
                timeline_results.append({
                    "step_name": f"{side.upper()} Pick {slot_num}",
                    "side": side,
                    "slot": col,
                    "status": "chosen",
                    "champion": champ,
                    "role": role_name,
                    "predictions": [],
                })
            else:
                # Slot vacío: predecir probabilísticamente qué rol se elegirá
                # Encontrar los roles que quedan vacíos para este bando
                empty_roles = [r for r, c in (state.blue_picks.items() if side == "blue" else state.red_picks.items()) if not c]
                
                # Calcular distribución histórica del slot
                role_counts = {}
                for r in ["top", "jg", "mid", "bot", "sup"]:
                    r_upper = r.upper() if r != "sup" else "SUPPORT"
                    if r_upper not in empty_roles:
                        continue
                    
                    col_role = f"_lc_{side}_{r}"
                    lc_col = f"_lc_{col}"
                    if col_role in df_matched.columns and lc_col in df_matched.columns:
                        matches = (df_matched[lc_col] == df_matched[col_role]).sum()
                        role_counts[r_upper] = float(matches)
                
                total_matches = sum(role_counts.values())
                predictions = []
                if total_matches > 0:
                    sorted_roles = sorted(role_counts.items(), key=lambda x: x[1], reverse=True)
                    for r_name, count in sorted_roles:
                        pct = count / total_matches
                        if pct > 0.0:
                            predictions.append({
                                "role": r_name,
                                "percentage": pct
                            })
                
                timeline_results.append({
                    "step_name": f"{side.upper()} Pick {slot_num}",
                    "side": side,
                    "slot": col,
                    "status": "empty",
                    "champion": None,
                    "role": None,
                    "predictions": predictions,
                })

        return timeline_results

    def query(
        self,
        state:           DraftState,
        our_side:        str,          # "blue" o "red"
        leagues:         list[str],
        patch:           str | None = None,
        patch_tolerance: int = 1,
        min_games:       int = 3,
        top_n:           int = 10,
    ) -> DraftAnalysisResult:
        """
        Dado un estado de draft (picks y bans conocidos):
        - Si no hay picks aún pero hay bans asignados, hace un match basado en solapamiento de bans.
        - De lo contrario, hace un match side-agnóstico de campeones pickeados.
        - Excluye campeones baneados y ya pickeados de las recomendaciones resultantes.
        """
        if not self.is_ready():
            return _empty_result()

        # 1. Filtro base de ligas y parches
        patches_list = [patch] if isinstance(patch, str) else patch
        df_base = self._filter_base(leagues, patches_list, patch_tolerance)

        if df_base.empty:
            return _empty_result()

        # 2. Match de draft state
        our_picks = state.known_picks(our_side)
        active_bans = [b.lower() for b in state.blue_bans + state.red_bans if b]

        mask_as_blue = pd.Series(True, index=df_base.index)
        mask_as_red  = pd.Series(True, index=df_base.index)

        has_picks = False
        for role, champ in our_picks.items():
            has_picks = True
            c_low = champ.lower()
            col_b = f"_lc_{ROLE_TO_COL['blue'][role]}"
            col_r = f"_lc_{ROLE_TO_COL['red'][role]}"
            if col_b in df_base.columns:
                mask_as_blue &= (df_base[col_b] == c_low)
            if col_r in df_base.columns:
                mask_as_red &= (df_base[col_r] == c_low)

        if not has_picks:
            if active_bans:
                all_ban_cols = [f"_lc_{c}" for c in BAN_COLS["blue"] + BAN_COLS["red"]]
                ban_overlap_count = pd.Series(0, index=df_base.index)
                for col in all_ban_cols:
                    if col in df_base.columns:
                        ban_overlap_count += df_base[col].isin(active_bans).astype(int)
                df_matched = df_base[ban_overlap_count >= 1].copy()
                if df_matched.empty or len(df_matched) < min_games:
                    df_base_wide = self._filter_base(leagues, patches_list, patch_tolerance + 2)
                    ban_overlap_count_w = pd.Series(0, index=df_base_wide.index)
                    for col in all_ban_cols:
                        if col in df_base_wide.columns:
                            ban_overlap_count_w += df_base_wide[col].isin(active_bans).astype(int)
                    df_matched = df_base_wide[ban_overlap_count_w >= 1].copy()
                    if df_matched.empty:
                        df_matched = df_base_wide.copy()
            else:
                df_matched = df_base.copy()

            df_matched["matched_our_side"] = our_side
            df_matched["matched_rival_side"] = "red" if our_side == "blue" else "blue"
        else:
            df_as_blue = df_base[mask_as_blue].copy()
            df_as_blue["matched_our_side"] = "blue"
            df_as_blue["matched_rival_side"] = "red"

            df_as_red = df_base[mask_as_red].copy()
            df_as_red["matched_our_side"] = "red"
            df_as_red["matched_rival_side"] = "blue"

            df_matched = pd.concat([df_as_blue, df_as_red]).drop_duplicates(subset=["gameid", "matched_our_side"])

            if df_matched.empty or len(df_matched) < min_games:
                df_base_wide = self._filter_base(leagues, patches_list, patch_tolerance + 2)
                mask_as_blue_w = pd.Series(True, index=df_base_wide.index)
                mask_as_red_w  = pd.Series(True, index=df_base_wide.index)
                for role, champ in our_picks.items():
                    c_low = champ.lower()
                    col_b = f"_lc_{ROLE_TO_COL['blue'][role]}"
                    col_r = f"_lc_{ROLE_TO_COL['red'][role]}"
                    if col_b in df_base_wide.columns:
                        mask_as_blue_w &= (df_base_wide[col_b] == c_low)
                    if col_r in df_base_wide.columns:
                        mask_as_red_w &= (df_base_wide[col_r] == c_low)

                df_as_blue_w = df_base_wide[mask_as_blue_w].copy()
                df_as_blue_w["matched_our_side"] = "blue"
                df_as_blue_w["matched_rival_side"] = "red"

                df_as_red_w = df_base_wide[mask_as_red_w].copy()
                df_as_red_w["matched_our_side"] = "red"
                df_as_red_w["matched_rival_side"] = "blue"

                df_matched = pd.concat([df_as_blue_w, df_as_red_w]).drop_duplicates(subset=["gameid", "matched_our_side"])

        # Generar las columnas dinámicas de picks por side mapeado
        for role in ROLE_ORDER:
            col_b = ROLE_TO_COL["blue"][role]
            col_r = ROLE_TO_COL["red"][role]
            df_matched[f"rival_{role}"] = df_matched[col_b].where(df_matched["matched_rival_side"] == "blue", df_matched[col_r])
            df_matched[f"our_{role}"]   = df_matched[col_b].where(df_matched["matched_our_side"] == "blue", df_matched[col_r])

        n_games = len(df_matched)
        leagues_dist = df_matched["league"].value_counts().to_dict()
        patches_found = df_matched["patch"].unique().tolist()

        # 3. WR de la compo (solo si el draft está completo)
        wr_completa = None
        our_picks_map = state.blue_picks if our_side == "blue" else state.red_picks
        our_all_filled = all(bool(our_picks_map.get(r)) for r in ROLE_ORDER)
        if our_all_filled and n_games > 0:
            wins = (df_matched["winner"].str.lower() == df_matched["matched_our_side"].str.lower()).sum()
            wr_completa = float(wins / n_games)

        # Construir pool de ignorados (bans + ya elegidos)
        banned_champs = [b.lower() for b in state.blue_bans + state.red_bans if b]
        picked_champs = [p.lower() for p in list(state.blue_picks.values()) + list(state.red_picks.values()) if p]
        ignored_champs = set(banned_champs + picked_champs)

        # 4. Counter picks (qué pickeó el rival)
        rival_side = "red" if our_side == "blue" else "blue"
        rival_picks = state.known_picks(rival_side)
        ignore_roles = list(rival_picks.keys())

        counter_picks = self._build_counter_picks(df_matched, top_n=10, ignore_roles=ignore_roles, ignored_champs=ignored_champs)

        # 5. Next picks (para nuestras líneas vacías)
        empty_roles = state.empty_roles(our_side)
        next_picks  = self._build_next_picks(df_matched, empty_roles, top_n=10, ignored_champs=ignored_champs)

        return DraftAnalysisResult(
            counter_picks=counter_picks,
            next_picks=next_picks,
            n_matching_games=n_games,
            wr_compo_completa=wr_completa,
            leagues_distribution=leagues_dist,
            patches_found=sorted(patches_found, reverse=True),
        )

    def _aggregate_suggestions(
        self,
        df: pd.DataFrame,
        roles: list[str],
        col_prefix: str,
        side_col: str,
        top_n: int,
        ignored_champs: set[str],
        cls,
    ) -> dict[str, list]:
        """Agregación vectorizada para counter_picks y next_picks (sin groupby loops en Python)."""
        result: dict[str, list] = {}
        if df.empty:
            for r in roles:
                result[r] = []
            return result

        win_flag = (df["_lc_winner"] == df[side_col].str.lower()).astype(int)
        for role in roles:
            col = f"{col_prefix}_{role}"
            if col not in df.columns:
                result[role] = []
                continue
            valid_mask = df[col].notna()
            if ignored_champs:
                valid_mask &= ~df[col].str.lower().isin(ignored_champs)
            sub = df.loc[valid_mask, [col, "league"]].copy()
            if sub.empty:
                result[role] = []
                continue
            sub["_win"] = win_flag.loc[valid_mask]

            agg = sub.groupby(col, sort=False).agg(n_games=(col, "count"), wins=("_win", "sum"))
            agg["win_rate"] = agg["wins"] / agg["n_games"]
            agg = agg.sort_values(["n_games", "win_rate"], ascending=[False, False]).head(top_n)

            top_champs = set(agg.index)
            lg_sub = sub[sub[col].isin(top_champs)]
            lg_grp = lg_sub.groupby([col, "league"], sort=False).size()
            lg_map: dict[str, dict[str, int]] = {}
            for (ch, lg), cnt in lg_grp.items():
                lg_map.setdefault(ch, {})[lg] = int(cnt)

            result[role] = [
                cls(
                    champion=ch,
                    role=role,
                    win_rate=float(row["win_rate"]),
                    n_games=int(row["n_games"]),
                    leagues=lg_map.get(ch, {}),
                )
                for ch, row in agg.iterrows()
            ]
        return result

    def _build_counter_picks(
        self,
        df: pd.DataFrame,
        top_n: int,
        ignore_roles: list[str] = [],
        ignored_champs: set[str] = set(),
    ) -> dict[str, list[CounterSuggestion]]:
        """Extrae los picks más frecuentes del rival agrupados por línea con WR (vectorizado)."""
        roles = [r for r in ROLE_ORDER if r not in ignore_roles]
        return self._aggregate_suggestions(
            df, roles, "rival", "matched_rival_side", top_n, ignored_champs, CounterSuggestion
        )

    def _build_next_picks(
        self,
        df: pd.DataFrame,
        empty_roles: list[str],
        top_n: int = 10,
        ignored_champs: set[str] = set(),
    ) -> dict[str, list[PickSuggestion]]:
        """Para cada línea vacía, retorna los picks más frecuentes con WR (vectorizado)."""
        return self._aggregate_suggestions(
            df, empty_roles, "our", "matched_our_side", top_n, ignored_champs, PickSuggestion
        )




    def get_champion_stats(
        self,
        champion: str,
        role: str,
        leagues: list[str],
        patch: str | None = None,
        patch_tolerance: int = 2,
    ) -> dict:
        """Stats globales de un campeón en un rol (pick rate, ban rate, WR)."""
        if not self.is_ready():
            return {}

        patches = _expand_patch_range(patch, patch_tolerance) if patch else None
        df = self._filter_base(leagues, patches, patch_tolerance)
        total = len(df)
        if total == 0:
            return {}

        champ_norm = normalize_champ(champion)

        # Partidas donde fue pickeado
        pick_col_b = ROLE_TO_COL["blue"].get(role)
        pick_col_r = ROLE_TO_COL["red"].get(role)

        picked = pd.Series([False] * total, index=df.index)
        if pick_col_b and pick_col_b in df.columns:
            picked |= df[pick_col_b].str.lower() == champ_norm.lower()
        if pick_col_r and pick_col_r in df.columns:
            picked |= df[pick_col_r].str.lower() == champ_norm.lower()

        # Partidas donde fue baneado
        all_ban_cols = BAN_COLS["blue"] + BAN_COLS["red"]
        banned = pd.Series([False] * total, index=df.index)
        for bc in all_ban_cols:
            if bc in df.columns:
                banned |= df[bc].str.lower() == champ_norm.lower()

        df_picked = df[picked]
        wins_b = (df_picked[df_picked[pick_col_b].str.lower() == champ_norm.lower()]["winner"] == "Blue").sum() if pick_col_b and pick_col_b in df_picked.columns else 0
        wins_r = (df_picked[df_picked[pick_col_r].str.lower() == champ_norm.lower()]["winner"] == "Red").sum() if pick_col_r and pick_col_r in df_picked.columns else 0
        total_wins = wins_b + wins_r

        return {
            "champion":  champ_norm,
            "role":      role,
            "n_picked":  int(picked.sum()),
            "n_banned":  int(banned.sum()),
            "n_total_games": total,
            "pick_rate": picked.sum() / total if total > 0 else 0.0,
            "ban_rate":  banned.sum() / total if total > 0 else 0.0,
            "win_rate":  total_wins / int(picked.sum()) if picked.sum() > 0 else 0.0,
            "presence":  (picked.sum() + banned.sum()) / total if total > 0 else 0.0,
        }

    def get_pick_order_stats_map(
        self,
        leagues: list[str],
        patch: str | list[str] | None = None,
        patch_tolerance: int = 2,
    ) -> dict[tuple[str, str], dict]:
        """
        Calcula Blind vs Counter en lote para TODOS los campeones y roles en una sola pasada vectorizada.
        Clave de retorno: (champ_lower, role).
        """
        if not self.is_ready():
            return {}

        patches_list = [patch] if isinstance(patch, str) else patch
        df = self._filter_base(leagues, patches_list, patch_tolerance)
        if df.empty:
            return {}

        stats_map: dict[tuple[str, str], dict] = {}
        win_b = (df["_lc_winner"] == "blue")
        win_r = (df["_lc_winner"] == "red")

        for role in ROLE_ORDER:
            bc_lc = f"_lc_{ROLE_TO_COL['blue'][role]}"
            rc_lc = f"_lc_{ROLE_TO_COL['red'][role]}"
            bc_raw = ROLE_TO_COL["blue"][role]
            rc_raw = ROLE_TO_COL["red"][role]

            parts = []
            if bc_lc in df.columns:
                mb = df[bc_lc].notna()
                if mb.any():
                    parts.append(pd.DataFrame({
                        "champ_lc": df.loc[mb, bc_lc],
                        "champ": df.loc[mb, bc_raw],
                        "win": win_b.loc[mb].astype(int),
                        "is_counter": df.loc[mb, f"_is_counter_blue_{role}"].astype(int),
                    }))
            if rc_lc in df.columns:
                mr = df[rc_lc].notna()
                if mr.any():
                    parts.append(pd.DataFrame({
                        "champ_lc": df.loc[mr, rc_lc],
                        "champ": df.loc[mr, rc_raw],
                        "win": win_r.loc[mr].astype(int),
                        "is_counter": df.loc[mr, f"_is_counter_red_{role}"].astype(int),
                    }))

            if not parts:
                continue

            combined = pd.concat(parts, ignore_index=True)
            combined["blind"] = 1 - combined["is_counter"]
            combined["blind_win"] = combined["win"] * combined["blind"]
            combined["counter_win"] = combined["win"] * combined["is_counter"]

            agg = combined.groupby("champ_lc", sort=False).agg(
                champion=("champ", "first"),
                total_games=("win", "count"),
                n_blind=("blind", "sum"),
                n_counter=("is_counter", "sum"),
                blind_wins=("blind_win", "sum"),
                counter_wins=("counter_win", "sum"),
            )

            for champ_lc, row in agg.iterrows():
                total = int(row["total_games"])
                nb = int(row["n_blind"])
                nc = int(row["n_counter"])
                stats_map[(str(champ_lc), role)] = {
                    "champion": str(row["champion"]),
                    "role": role,
                    "total_games": total,
                    "n_blind": nb,
                    "n_counter": nc,
                    "blind_rate": nb / total if total > 0 else 0.0,
                    "counter_rate": nc / total if total > 0 else 0.0,
                    "win_rate_blind": float(row["blind_wins"]) / nb if nb > 0 else 0.0,
                    "win_rate_counter": float(row["counter_wins"]) / nc if nc > 0 else 0.0,
                }

        return stats_map

    def get_champion_pick_order_stats(
        self,
        champion: str,
        role: str,
        leagues: list[str],
        patch: str | list[str] | None = None,
        patch_tolerance: int = 2,
    ) -> dict:
        """
        Calcula estadísticas del campeón según orden de pick (Blind vs Counter) de forma vectorizada.
        """
        if not self.is_ready():
            return {}

        patches_list = [patch] if isinstance(patch, str) else patch
        df = self._filter_base(leagues, patches_list, patch_tolerance)
        if df.empty:
            return {}

        champ_norm = normalize_champ(champion)
        c_low = champ_norm.lower()
        bc_lc = f"_lc_{ROLE_TO_COL['blue'].get(role, '')}"
        rc_lc = f"_lc_{ROLE_TO_COL['red'].get(role, '')}"

        mb = (df[bc_lc] == c_low) if bc_lc in df.columns else pd.Series(False, index=df.index)
        mr = (df[rc_lc] == c_low) if rc_lc in df.columns else pd.Series(False, index=df.index)

        n_b_rows = int(mb.sum())
        n_r_rows = int(mr.sum())
        total_picked = n_b_rows + n_r_rows
        if total_picked == 0:
            return {}

        is_counter_b = df.loc[mb, f"_is_counter_blue_{role}"] if n_b_rows else pd.Series(dtype=bool)
        is_counter_r = df.loc[mr, f"_is_counter_red_{role}"] if n_r_rows else pd.Series(dtype=bool)
        win_b = (df.loc[mb, "_lc_winner"] == "blue") if n_b_rows else pd.Series(dtype=bool)
        win_r = (df.loc[mr, "_lc_winner"] == "red") if n_r_rows else pd.Series(dtype=bool)

        n_counter = int(is_counter_b.sum()) + int(is_counter_r.sum())
        n_blind = total_picked - n_counter
        blind_wins = int((win_b & ~is_counter_b).sum()) + int((win_r & ~is_counter_r).sum())
        counter_wins = int((win_b & is_counter_b).sum()) + int((win_r & is_counter_r).sum())

        return {
            "champion": champ_norm,
            "role": role,
            "total_games": total_picked,
            "n_blind": n_blind,
            "n_counter": n_counter,
            "blind_rate": n_blind / total_picked,
            "counter_rate": n_counter / total_picked,
            "win_rate_blind": blind_wins / n_blind if n_blind > 0 else 0.0,
            "win_rate_counter": counter_wins / n_counter if n_counter > 0 else 0.0,
        }

    def get_champion_matchup_stats(
        self,
        champion: str,
        rival_champion: str | None,
        role: str,
        leagues: list[str],
        patch: str | list[str] | None = None,
        patch_tolerance: int = 3,
    ) -> dict:
        """
        Calcula estadísticas de enfrentamiento directo (Matchup Head-to-Head) en un rol dado.
        """
        if not self.is_ready():
            return {}

        champ_norm = normalize_champ(champion)
        rival_norm = normalize_champ(rival_champion) if rival_champion else None

        if not rival_norm:
            return {"win_rate": None, "n_games": 0}

        patches_list = [patch] if isinstance(patch, str) else patch
        df = self._filter_base(leagues, patches_list, patch_tolerance)
        if df.empty:
            return {"win_rate": None, "n_games": 0}

        bc_lc = f"_lc_{ROLE_TO_COL['blue'].get(role, '')}"
        rc_lc = f"_lc_{ROLE_TO_COL['red'].get(role, '')}"
        if bc_lc not in df.columns or rc_lc not in df.columns:
            return {"win_rate": None, "n_games": 0}

        c_low, r_low = champ_norm.lower(), rival_norm.lower()
        cond1 = (df[bc_lc] == c_low) & (df[rc_lc] == r_low)
        cond2 = (df[rc_lc] == c_low) & (df[bc_lc] == r_low)

        n1 = int(cond1.sum())
        n2 = int(cond2.sum())
        n_games = n1 + n2
        if n_games == 0:
            return {"win_rate": None, "n_games": 0}

        wins_blue = int((df.loc[cond1, "_lc_winner"] == "blue").sum()) if n1 else 0
        wins_red = int((df.loc[cond2, "_lc_winner"] == "red").sum()) if n2 else 0
        total_wins = wins_blue + wins_red

        return {
            "win_rate": total_wins / n_games,
            "n_games": n_games,
        }


# ─────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────

def _expand_patch_range(patch: str | list[str] | None, tolerance: int) -> list[str] | None:
    """
    Expande un patch (o lista de patches) a una lista de patches cercanos.
    """
    if patch is None:
        return None
    if isinstance(patch, list):
        expanded = set()
        for p in patch:
            res = _expand_patch_range(p, tolerance)
            if res:
                expanded.update(res)
        return list(expanded) if expanded else None
    try:
        major, minor = map(int, patch.split("."))
        patches = []
        for delta in range(-tolerance, tolerance + 1):
            m = minor + delta
            if m > 0:
                patches.append(f"{major}.{m}")
        return patches
    except Exception:
        return [patch]


def _empty_result() -> DraftAnalysisResult:
    return DraftAnalysisResult(
        counter_picks={},
        next_picks={},
        n_matching_games=0,
        wr_compo_completa=None,
        leagues_distribution={},
        patches_found=[],
    )
