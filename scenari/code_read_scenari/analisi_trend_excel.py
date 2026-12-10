#!/usr/bin/env python3
"""
analisi_trend_excel.py - Legge tutti i file Excel per stazione prodotti da
genera_serie_excel.py (fogli: storico, rcp45, rcp85) e calcola:

  1) media climatologica per mese (1-12), per fascia_oraria e per ciascun
     turno stagionale
  2) media per anno-mese (serie storica mensile continua), stessi raggruppamenti
  3) trend su queste serie, con DUE metodi in parallelo:
       - regressione lineare OLS (pendenza/anno, p-value, R^2)
       - Mann-Kendall (significativita') + Sen's slope (pendenza/anno robusta)
     Il trend "complessivo" (tutti i mesi insieme) viene calcolato sui dati
     DESTAGIONALIZZATI (anomalia rispetto alla climatologia mensile), come
     e' prassi in climatologia: mischiare mesi diversi senza rimuovere il
     ciclo stagionale distorce sistematicamente la pendenza stimata. Viene
     inoltre calcolato un trend separato per ciascun mese dell'anno (dove
     la destagionalizzazione non serve, i dati sono gia' di un solo mese).
  4) grafici:
       - un file per stazione (serie temporale + trend), sia per fascia_oraria
         che per turni stagionali
       - un riepilogo aggregato (boxplot della distribuzione dei trend su
         tutte le stazioni), sia per fascia_oraria che per turni stagionali

Utilizzo:
  ./analisi_trend_excel.py excel_stazioni [opzioni]

Esempi:
  ./analisi_trend_excel.py excel_stazioni
  ./analisi_trend_excel.py excel_stazioni --station Firenze --station Pisa
  ./analisi_trend_excel.py excel_stazioni --include-wtl
  ./analisi_trend_excel.py excel_stazioni --skip-station-plots   # solo tabelle + riepilogo

Requisiti: pandas, numpy, scipy, matplotlib, openpyxl, pymannkendall
  pip install pymannkendall --break-system-packages
"""

import argparse
import logging
import os
import re
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    print("Errore: matplotlib non installato. pip install matplotlib --break-system-packages", file=sys.stderr)
    sys.exit(1)

try:
    from scipy import stats as scipy_stats
except ImportError:
    print("Errore: scipy non installato. pip install scipy --break-system-packages", file=sys.stderr)
    sys.exit(1)

try:
    import pymannkendall as mk
except ImportError:
    print(
        "Errore: il modulo 'pymannkendall' non e' installato.\n"
        "Installalo con: pip install pymannkendall --break-system-packages",
        file=sys.stderr,
    )
    sys.exit(1)

warnings.filterwarnings("ignore", category=FutureWarning)


# ============================================================
# LOGGING
# ============================================================

class ColorFormatter(logging.Formatter):
    COLORS = {"INFO": "\033[1;34m", "WARNING": "\033[1;33m", "ERROR": "\033[1;31m"}
    RESET = "\033[0m"

    def format(self, record):
        color = self.COLORS.get(record.levelname, "")
        label = {"INFO": "INFO", "WARNING": "ATTENZIONE", "ERROR": "ERRORE"}.get(
            record.levelname, record.levelname
        )
        prefix = f"{color}[{label}]{self.RESET}" if color else f"[{label}]"
        return f"{prefix} {record.getMessage()}"


log = logging.getLogger("analisi_trend_excel")
log.setLevel(logging.INFO)
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(ColorFormatter())
log.addHandler(_h)


def print_header(title: str) -> None:
    print()
    print("=" * 60)
    print(f"  {title}")
    print("=" * 60)


# ============================================================
# COSTANTI
# ============================================================

SCENARIOS_DEFAULT = ["storico", "rcp45", "rcp85"]
SCENARIO_COLORS = {"storico": "#2E4E6E", "rcp45": "#E29A2E", "rcp85": "#B23A3A"}
FASCIA_ORDER_FALLBACK = ["Notte (00-05)", "Mattina (06-11)", "Pomeriggio (12-17)", "Sera (18-23)"]
TURNO_COL_RE = re.compile(r"^\d{1,2}-\d{1,2}$")
MESI_NOMI = ["Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic"]

_RCPARAMS_DESIDERATI = {
    "figure.dpi": 100,
    "savefig.dpi": 300,
    "font.size": 9,
    "axes.titlesize": 10,
    "axes.labelsize": 9,
    "legend.fontsize": 8,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "figure.constrained_layout.use": True,
}
_USE_TIGHT_LAYOUT_FALLBACK = False
for _key, _val in _RCPARAMS_DESIDERATI.items():
    try:
        plt.rcParams[_key] = _val
    except KeyError:
        # Parametro non supportato da questa versione di matplotlib
        # (es. matplotlib vecchio su Python 3.6): lo si ignora.
        if _key == "figure.constrained_layout.use":
            _USE_TIGHT_LAYOUT_FALLBACK = True


def save_figure(fig, base: Path, dpi: int, formats: list) -> None:
    """Salva la figura nei formati richiesti; se constrained_layout non era
    disponibile (matplotlib vecchio), applica tight_layout come fallback
    prima di salvare."""
    if _USE_TIGHT_LAYOUT_FALLBACK:
        try:
            fig.tight_layout()
        except Exception:
            pass
    for fmt in formats:
        fig.savefig(f"{base}.{fmt}", dpi=dpi, bbox_inches="tight")


# ============================================================
# LETTURA E AGGREGAZIONE PER STAZIONE
# ============================================================

def detect_value_columns(df: pd.DataFrame, include_wtl: bool) -> list:
    """Trova le colonne su cui calcolare climatologia/trend: la variabile
    principale (termina in '_C') e, se richiesto, le colonne WTL."""
    cols = [c for c in df.columns if c.endswith("_C")]
    if include_wtl:
        cols += [c for c in ["UP_airTI_WTL", "mean_airTI_WTL", "LP_airTI_WTL"] if c in df.columns]
    return cols


def build_long_groups(df: pd.DataFrame, value_col: str) -> pd.DataFrame:
    """Costruisce la tabella lunga (gruppo_tipo, gruppo, anno, mese, media)
    a partire dal foglio grezzo, per fascia_oraria e per ogni turno booleano."""
    rows = []

    if "fascia_oraria" in df.columns:
        g = (
            df.groupby(["anno", "mese", "fascia_oraria"], observed=True)[value_col]
            .mean()
            .reset_index()
            .rename(columns={"fascia_oraria": "gruppo", value_col: "media"})
        )
        g["gruppo_tipo"] = "fascia_oraria"
        rows.append(g)

    turno_cols = [c for c in df.columns if TURNO_COL_RE.match(c)]
    for col in turno_cols:
        sub = df[df[col] == True]  # noqa: E712
        if sub.empty:
            continue
        g = sub.groupby(["anno", "mese"])[value_col].mean().reset_index().rename(columns={value_col: "media"})
        g["gruppo_tipo"] = "turno_stagionale"
        g["gruppo"] = col
        rows.append(g)

    if not rows:
        return pd.DataFrame(columns=["gruppo_tipo", "gruppo", "anno", "mese", "media"])

    return pd.concat(rows, ignore_index=True)[["gruppo_tipo", "gruppo", "anno", "mese", "media"]]


def read_station_scenario(path: Path, scenario: str, include_wtl: bool):
    """Legge un foglio (scenario) di un file stazione e restituisce, per
    ciascuna colonna valore analizzata, la tabella lunga anno-mese."""
    df = pd.read_excel(path, sheet_name=scenario, engine="openpyxl")
    if "datetime" not in df.columns:
        raise ValueError(f"colonna 'datetime' assente nel foglio '{scenario}'")
    df["datetime"] = pd.to_datetime(df["datetime"])
    df["anno"] = df["datetime"].dt.year
    df["mese"] = df["datetime"].dt.month

    value_cols = detect_value_columns(df, include_wtl)
    if not value_cols:
        raise ValueError("nessuna colonna valore riconosciuta (attesa una colonna '*_C')")

    result = {}
    for vc in value_cols:
        result[vc] = build_long_groups(df, vc)
    return result


# ============================================================
# TREND: OLS + MANN-KENDALL / SEN'S SLOPE
# ============================================================

def sen_slope_per_year(x: np.ndarray, y: np.ndarray) -> float:
    """Pendenza di Sen (mediana delle pendenze a coppie), vettorizzata,
    usando x in anni decimali cosi' il risultato e' gia' 'per anno'."""
    xi = x[:, None]
    xj = x[None, :]
    yi = y[:, None]
    yj = y[None, :]
    dx = xj - xi
    dy = yj - yi
    mask = dx > 0
    if not mask.any():
        return np.nan
    return float(np.median(dy[mask] / dx[mask]))


def significance_stars(p: float) -> str:
    if np.isnan(p):
        return ""
    if p < 0.001:
        return "***"
    if p < 0.01:
        return "**"
    if p < 0.05:
        return "*"
    return "ns"


def compute_trend(anno_arr: np.ndarray, mese_arr: np.ndarray, media_arr: np.ndarray, min_points: int) -> dict:
    """Calcola trend OLS e Mann-Kendall+Sen su una serie (anno,mese)->media,
    usando l'anno decimale come tempo.

    Se la serie copre piu' di un mese (caso 'trend complessivo', tutti i mesi
    insieme), i valori vengono prima DESTAGIONALIZZATI (si sottrae la media
    climatologica di ciascun mese calcolata sulla stessa serie) prima di
    stimare il trend. Senza questo passaggio la pendenza risulterebbe
    sistematicamente distorta: un ciclo stagionale correlato con la
    variabile tempo produce una pendenza spuria anche su un numero intero
    di cicli (fatto matematico, non un dettaglio implementativo).
    Per il trend calcolato su un singolo mese (serie gia' filtrata a un
    solo mese) la destagionalizzazione e' un'operazione nulla."""
    order = np.lexsort((mese_arr, anno_arr))
    anno_arr, mese_arr, media_arr = anno_arr[order], mese_arr[order], media_arr[order]
    x = anno_arr + (mese_arr - 0.5) / 12.0
    y_raw = media_arr

    n = len(y_raw)
    out = {
        "n_punti": n,
        "anno_min": int(anno_arr.min()) if n else None,
        "anno_max": int(anno_arr.max()) if n else None,
        "ols_slope_per_anno": np.nan, "ols_pvalue": np.nan, "ols_r2": np.nan,
        "mk_trend": None, "mk_pvalue": np.nan, "sen_slope_per_anno": np.nan,
    }
    if n < min_points:
        return out

    # Destagionalizza: sottrae la climatologia mensile calcolata su questa
    # stessa serie (no-op se c'e' un solo mese, come nel trend per-mese)
    clim_per_mese = pd.Series(y_raw).groupby(mese_arr).transform("mean").values
    y = y_raw - clim_per_mese

    res = scipy_stats.linregress(x, y)
    out["ols_slope_per_anno"] = res.slope
    out["ols_pvalue"] = res.pvalue
    out["ols_r2"] = res.rvalue ** 2

    mk_res = mk.original_test(y)
    out["mk_trend"] = mk_res.trend
    out["mk_pvalue"] = mk_res.p
    out["sen_slope_per_anno"] = sen_slope_per_year(x, y)
    return out


# ============================================================
# GRAFICI PER STAZIONE
# ============================================================

def plot_station_grouping(station: str, gruppo_tipo: str, scenario_data: dict, groups_order: list,
                           value_col: str, out_dir: Path, dpi: int, formats: list, min_points: int):
    """Un file per stazione: pannelli per ciascun gruppo (fascia o turno),
    linee per scenario, con retta di trend OLS sovrapposta e annotazione."""
    n_groups = len(groups_order)
    ncols = 2 if gruppo_tipo == "fascia_oraria" else 4
    nrows = int(np.ceil(n_groups / ncols))

    fig, axes = plt.subplots(nrows, ncols, figsize=(4.6 * ncols, 3.0 * nrows), squeeze=False)
    axes_flat = axes.flatten()

    any_data = False
    for i, gruppo in enumerate(groups_order):
        ax = axes_flat[i]
        has_any_scenario = False
        for scenario, long_df in scenario_data.items():
            sub = long_df[long_df["gruppo"] == gruppo]
            if sub.empty:
                continue
            has_any_scenario = True
            any_data = True
            x = sub["anno"].values + (sub["mese"].values - 0.5) / 12.0
            y = sub["media"].values
            order = np.argsort(x)
            x, y = x[order], y[order]
            color = SCENARIO_COLORS.get(scenario, None)
            ax.plot(x, y, marker="o", markersize=1.5, linewidth=0.5, alpha=0.45, color=color, label=scenario)

            if len(y) >= min_points:
                # Destagionalizza per stimare la pendenza (altrimenti il ciclo
                # stagionale distorce la pendenza, vedi compute_trend);
                # la retta viene poi ridisegnata sulla scala originale,
                # centrata sulla media osservata.
                mese_sub = sub["mese"].values[order]
                clim_per_mese = pd.Series(y).groupby(mese_sub).transform("mean").values
                y_anom = y - clim_per_mese
                res = scipy_stats.linregress(x, y_anom)
                x_line = np.array([x.min(), x.max()])
                y_line = y.mean() + res.slope * (x_line - x.mean())
                ax.plot(x_line, y_line, linestyle="-", linewidth=3.2, color="white", solid_capstyle="round", zorder=4)
                ax.plot(x_line, y_line, linestyle="--", linewidth=1.8, color=color, zorder=5)
                stars = significance_stars(res.pvalue)
                ax.text(
                    0.02, 0.95 - 0.12 * list(scenario_data.keys()).index(scenario),
                    f"{scenario}: {res.slope:+.3f}/anno {stars}",
                    transform=ax.transAxes, fontsize=6.5, color=color, va="top",
                )

        ax.set_title(str(gruppo), fontsize=9)
        ax.set_ylabel(value_col)
        if not has_any_scenario:
            ax.set_visible(False)

    for j in range(n_groups, len(axes_flat)):
        axes_flat[j].set_visible(False)

    if not any_data:
        plt.close(fig)
        return False

    handles, labels = axes_flat[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="upper center", ncol=len(labels), bbox_to_anchor=(0.5, 1.04))

    fig.suptitle(f"{station} — {value_col} — {gruppo_tipo.replace('_', ' ')}", fontsize=11, y=1.08)

    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"{station}_{value_col}_{gruppo_tipo}"
    save_figure(fig, base, dpi, formats)
    plt.close(fig)
    return True


# ============================================================
# CONFRONTO SCENARI (STORICO vs RCP45 vs RCP85) PER MESE
# ============================================================

def plot_scenario_climatology_comparison(station: str, gruppo_tipo: str, scenario_data: dict,
                                           groups_order: list, value_col: str, out_dir: Path,
                                           dpi: int, formats: list):
    """Un file per stazione: per ciascun gruppo (fascia_oraria o turno
    stagionale) confronta la climatologia mensile (media +/- 1 std tra gli
    anni) di storico/rcp45/rcp85 con barre raggruppate, mese per mese.
    Rende immediato vedere lo spostamento atteso tra scenari, mese per mese,
    per una singola fascia/turno."""
    n_groups = len(groups_order)
    ncols = 2 if gruppo_tipo == "fascia_oraria" else 4
    nrows = int(np.ceil(n_groups / ncols))

    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 3.2 * nrows), squeeze=False)
    axes_flat = axes.flatten()

    scenarios_present = [s for s in SCENARIOS_DEFAULT if s in scenario_data]
    n_scen = len(scenarios_present)
    bar_width = 0.8 / max(1, n_scen)
    months = np.arange(1, 13)

    any_data = False
    for i, gruppo in enumerate(groups_order):
        ax = axes_flat[i]
        has_any = False
        for si, scenario in enumerate(scenarios_present):
            long_df = scenario_data[scenario]
            sub = long_df[long_df["gruppo"] == gruppo]
            if sub.empty:
                continue
            clim = sub.groupby("mese")["media"].agg(["mean", "std", "count"]).reindex(months)
            if clim["mean"].dropna().empty:
                continue
            has_any = True
            any_data = True
            offset = (si - (n_scen - 1) / 2) * bar_width
            color = SCENARIO_COLORS.get(scenario, None)
            yerr = clim["std"].values
            ax.bar(months + offset, clim["mean"].values, width=bar_width * 0.95,
                   yerr=yerr, capsize=1.5, color=color, alpha=0.85, label=scenario,
                   error_kw={"elinewidth": 0.6, "alpha": 0.6})

        ax.set_title(str(gruppo), fontsize=9)
        ax.set_ylabel(value_col)
        ax.set_xticks(months)
        ax.set_xticklabels(MESI_NOMI, fontsize=7)
        if not has_any:
            ax.set_visible(False)

    for j in range(n_groups, len(axes_flat)):
        axes_flat[j].set_visible(False)

    if not any_data:
        plt.close(fig)
        return False

    handles, labels = axes_flat[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="upper center", ncol=len(labels), bbox_to_anchor=(0.5, 1.04))

    fig.suptitle(
        f"{station} — {value_col} — confronto climatologia mensile (storico vs proiezioni) — {gruppo_tipo.replace('_', ' ')}",
        fontsize=11, y=1.08,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"{station}_{value_col}_{gruppo_tipo}_confronto_scenari"
    save_figure(fig, base, dpi, formats)
    plt.close(fig)
    return True


# ============================================================
# CHANGE-POINT (TEST DI PETTITT) E CONFRONTO PERIODI
# ============================================================

def pettitt_test(y: np.ndarray) -> dict:
    """Test di Pettitt (non-parametrico) per individuare un singolo punto di
    rottura (change-point) nella media di una serie. Implementazione diretta
    (pymannkendall non lo include in questa versione): per ogni possibile
    punto di taglio t si calcola la statistica U_t basata sui confronti a
    coppie tra le due sotto-serie; il change-point e' l'indice che massimizza
    |U_t|, con p-value approssimato (Pettitt, 1979)."""
    n = len(y)
    out = {"cp_index": None, "cp_pvalue": np.nan, "media_prima": np.nan,
           "media_dopo": np.nan, "delta_cp": np.nan}
    if n < 4:
        return out

    sign_matrix = np.sign(y[:, None] - y[None, :])  # n x n
    U = np.cumsum(sign_matrix.sum(axis=1))[: n - 1]  # U_t per t=1..n-1 (indici 0..n-2)
    K = np.max(np.abs(U))
    t_idx = int(np.argmax(np.abs(U)))  # 0-based: rottura tra t_idx e t_idx+1

    p = 2.0 * np.exp((-6.0 * K ** 2) / (n ** 3 + n ** 2))
    p = float(min(1.0, p))

    out["cp_index"] = t_idx + 1  # numero di punti nel primo tratto (1-based)
    out["cp_pvalue"] = p
    out["media_prima"] = float(np.mean(y[: t_idx + 1]))
    out["media_dopo"] = float(np.mean(y[t_idx + 1:]))
    out["delta_cp"] = out["media_dopo"] - out["media_prima"]
    return out


def compute_changepoint(anno_arr: np.ndarray, mese_arr: np.ndarray, media_arr: np.ndarray, min_points: int) -> dict:
    """Applica il test di Pettitt sulla serie destagionalizzata (stessa
    logica di compute_trend) e traduce l'indice di rottura in anno-mese."""
    order = np.lexsort((mese_arr, anno_arr))
    anno_arr, mese_arr, media_arr = anno_arr[order], mese_arr[order], media_arr[order]
    n = len(media_arr)
    out = {"n_punti": n, "cp_anno": None, "cp_mese": None, "cp_pvalue": np.nan,
           "cp_significativo": None, "media_prima": np.nan, "media_dopo": np.nan, "delta_cp": np.nan}
    if n < min_points:
        return out

    clim_per_mese = pd.Series(media_arr).groupby(mese_arr).transform("mean").values
    y = media_arr - clim_per_mese

    res = pettitt_test(y)
    if res["cp_index"] is None:
        return out
    idx = res["cp_index"] - 1  # ultimo punto del tratto "prima" (0-based)
    out["cp_anno"] = int(anno_arr[idx])
    out["cp_mese"] = int(mese_arr[idx])
    out["cp_pvalue"] = res["cp_pvalue"]
    out["cp_significativo"] = bool(res["cp_pvalue"] < 0.05)
    out["media_prima"] = res["media_prima"]
    out["media_dopo"] = res["media_dopo"]
    out["delta_cp"] = res["delta_cp"]
    return out


def compute_period_comparison(anno_arr: np.ndarray, media_arr: np.ndarray, n_years: int) -> dict:
    """Confronta la media dei primi N anni della serie con la media degli
    ultimi N anni (sugli anni-calendario distinti presenti, non sui singoli
    punti), utile per quantificare rapidamente lo spostamento tra inizio e
    fine periodo senza passare dal trend lineare."""
    out = {"anni_confrontati": 0, "media_primi_anni": np.nan, "media_ultimi_anni": np.nan,
           "delta": np.nan, "delta_pct": np.nan}
    anni_unici = np.unique(anno_arr)
    if len(anni_unici) < 2 * n_years:
        n_years_eff = max(1, len(anni_unici) // 2)
    else:
        n_years_eff = n_years
    if n_years_eff < 1:
        return out

    primi = anni_unici[:n_years_eff]
    ultimi = anni_unici[-n_years_eff:]
    val_primi = media_arr[np.isin(anno_arr, primi)]
    val_ultimi = media_arr[np.isin(anno_arr, ultimi)]
    if len(val_primi) == 0 or len(val_ultimi) == 0:
        return out

    m_primi = float(np.mean(val_primi))
    m_ultimi = float(np.mean(val_ultimi))
    out["anni_confrontati"] = n_years_eff
    out["media_primi_anni"] = m_primi
    out["media_ultimi_anni"] = m_ultimi
    out["delta"] = m_ultimi - m_primi
    out["delta_pct"] = (m_ultimi - m_primi) / abs(m_primi) * 100 if m_primi != 0 else np.nan
    return out


# ============================================================
# RIEPILOGO AGGREGATO (BOXPLOT MULTI-STAZIONE)
# ============================================================

def plot_aggregate_boxplot(trend_df: pd.DataFrame, gruppo_tipo: str, value_col: str,
                            groups_order: list, out_dir: Path, dpi: int, formats: list):
    """Boxplot della distribuzione (su tutte le stazioni) della pendenza di
    Sen per ciascun gruppo, un pannello colorato per scenario."""
    sub = trend_df[(trend_df["gruppo_tipo"] == gruppo_tipo) & (trend_df["value_col"] == value_col)]
    sub = sub.dropna(subset=["sen_slope_per_anno"])
    if sub.empty:
        return False

    scenarios = [s for s in SCENARIOS_DEFAULT if s in sub["scenario"].unique()]
    n_groups = len(groups_order)

    fig, ax = plt.subplots(figsize=(1.4 * n_groups * max(1, len(scenarios)) + 2, 4.5))

    positions = []
    data = []
    colors = []
    tick_positions = []
    tick_labels = []
    width = 0.7
    gap_between_groups = 1.2

    pos = 0.0
    for gruppo in groups_order:
        group_start = pos
        for scenario in scenarios:
            vals = sub[(sub["gruppo"] == gruppo) & (sub["scenario"] == scenario)]["sen_slope_per_anno"].values
            if len(vals) == 0:
                pos += 1
                continue
            data.append(vals)
            positions.append(pos)
            colors.append(SCENARIO_COLORS.get(scenario, "gray"))
            pos += 1
        tick_positions.append((group_start + pos - 1) / 2)
        tick_labels.append(str(gruppo))
        pos += gap_between_groups

    if not data:
        plt.close(fig)
        return False

    bp = ax.boxplot(data, positions=positions, widths=width, patch_artist=True, showfliers=False)
    for patch, color in zip(bp["boxes"], colors):
        patch.set_facecolor(color)
        patch.set_alpha(0.6)
    for median in bp["medians"]:
        median.set_color("black")

    ax.axhline(0, color="gray", linewidth=0.8, linestyle=":")
    ax.set_xticks(tick_positions)
    ax.set_xticklabels(tick_labels, rotation=20, ha="right")
    ax.set_ylabel(f"Pendenza di Sen ({value_col} / anno)")
    ax.set_title(f"Distribuzione dei trend su tutte le stazioni — {gruppo_tipo.replace('_', ' ')} — {value_col}")

    legend_handles = [plt.Rectangle((0, 0), 1, 1, facecolor=SCENARIO_COLORS.get(s, "gray"), alpha=0.6, label=s)
                       for s in scenarios]
    ax.legend(handles=legend_handles, loc="best")

    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"riepilogo_{value_col}_{gruppo_tipo}"
    save_figure(fig, base, dpi, formats)
    plt.close(fig)
    return True


# ============================================================
# CARICO MACCHINA (leggero, opzionale)
# ============================================================

def wait_for_load(max_load: float, check_interval: int, throttle: bool) -> None:
    if not throttle:
        return
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return
    waited = 0
    while load1 > max_load:
        if waited == 0:
            log.warning(f"Carico macchina alto (loadavg={load1:.2f} > max={max_load}), attendo...")
        time.sleep(check_interval)
        waited += check_interval
        load1 = os.getloadavg()[0]


def lower_own_priority(nice_level: int) -> None:
    try:
        os.nice(nice_level)
    except (OSError, AttributeError):
        pass


# ============================================================
# ARGOMENTI
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Climatologia, serie anno-mese e trend (OLS + Mann-Kendall/Sen) da Excel per stazione.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input_dir", help="Directory con i file .xlsx per stazione (es. excel_stazioni)")
    parser.add_argument("--output-dir", default="analisi_trend", help="Directory di output (default: analisi_trend)")
    parser.add_argument("--station", action="append", default=None,
                         help="Elabora solo la/le stazione/i indicata/e (ripetibile). Default: tutte")
    parser.add_argument("--scenarios", default=",".join(SCENARIOS_DEFAULT),
                         help=f"Fogli/scenari da considerare, separati da virgola (default: {','.join(SCENARIOS_DEFAULT)})")
    parser.add_argument("--include-wtl", action="store_true",
                         help="Analizza anche le colonne WTL (UP/mean/LP_airTI_WTL), non solo la temperatura")
    parser.add_argument("--min-points", type=int, default=8,
                         help="Numero minimo di punti anno-mese per calcolare un trend (default: 8)")

    parser.add_argument("--skip-station-plots", action="store_true",
                         help="Salta i grafici dettagliati per stazione (solo tabelle + riepilogo aggregato)")
    parser.add_argument("--skip-aggregate-plot", action="store_true",
                         help="Salta il riepilogo aggregato multi-stazione")
    parser.add_argument("--skip-scenario-comparison", action="store_true",
                         help="Salta i grafici di confronto climatologia mensile storico/rcp45/rcp85")
    parser.add_argument("--skip-changepoint", action="store_true",
                         help="Salta il test di Pettitt (change-point) sulle serie")
    parser.add_argument("--period-years", type=int, default=10,
                         help="Numero di anni da confrontare a inizio/fine serie per il confronto periodi (default: 10)")
    parser.add_argument("--skip-excel-export", action="store_true",
                         help="Salta l'export riepilogativo in un unico file Excel multi-foglio")
    parser.add_argument("--dpi", type=int, default=300, help="Risoluzione immagini raster (default: 300)")
    parser.add_argument("--formats", default="png,pdf",
                         help="Formati grafici da salvare, separati da virgola (default: png,pdf)")

    parser.add_argument("--max-load", type=float, default=None, help="Soglia loadavg (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30, help="Secondi tra i controlli di carico")
    parser.add_argument("--nice-level", type=int, default=10, help="Livello nice (default: 10)")
    parser.add_argument("--no-throttle", action="store_true", help="Disattiva controllo carico e nice")

    return parser.parse_args()


# ============================================================
# MAIN
# ============================================================

def main():
    args = parse_args()

    input_dir = Path(args.input_dir)
    if not input_dir.is_dir():
        log.error(f"Directory non trovata: {input_dir}")
        sys.exit(1)

    output_dir = Path(args.output_dir)
    tables_dir = output_dir / "tabelle"
    plots_station_dir = output_dir / "grafici" / "per_stazione"
    plots_summary_dir = output_dir / "grafici" / "riepilogo"
    plots_scenario_dir = output_dir / "grafici" / "confronto_scenari"
    tables_dir.mkdir(parents=True, exist_ok=True)

    throttle = not args.no_throttle
    max_load = args.max_load if args.max_load is not None else (os.cpu_count() or 4)
    if throttle:
        lower_own_priority(args.nice_level)

    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    formats = [f.strip() for f in args.formats.split(",") if f.strip()]

    files = sorted(input_dir.glob("*.xlsx"))
    files = [f for f in files if not f.name.startswith("~$")]
    if args.station:
        wanted = set(args.station)
        files = [f for f in files if f.stem in wanted]

    if not files:
        log.error(f"Nessun file .xlsx trovato in {input_dir}" + (" per le stazioni richieste" if args.station else ""))
        sys.exit(1)

    print_header("ANALISI TREND — CLIMATOLOGIA, SERIE ANNO-MESE, OLS + MANN-KENDALL/SEN")
    log.info(f"Directory input: {input_dir}  ({len(files)} stazioni)")
    log.info(f"Scenari: {scenarios}")
    log.info(f"Colonne WTL incluse: {args.include_wtl}")
    log.info(f"Grafici per stazione: {'NO' if args.skip_station_plots else 'SI'}  |  Riepilogo aggregato: {'NO' if args.skip_aggregate_plot else 'SI'}")
    print()

    all_annomese = []   # righe: station, scenario, value_col, gruppo_tipo, gruppo, anno, mese, media
    all_trend_overall = []
    all_trend_permese = []
    all_changepoint = []
    all_period_comparison = []
    groups_seen = {"fascia_oraria": [], "turno_stagionale": []}

    for i, path in enumerate(files, start=1):
        station = path.stem
        wait_for_load(max_load, args.check_interval, throttle)
        print(f"[{i}/{len(files)}] {station}... ", end="")

        try:
            xl = pd.ExcelFile(path, engine="openpyxl")
        except Exception as e:
            print(f"FALLITO (apertura: {e})")
            continue

        present_scenarios = [s for s in scenarios if s in xl.sheet_names]
        if not present_scenarios:
            print("SALTATO (nessuno scenario richiesto presente)")
            continue

        station_value_data = {}  # value_col -> scenario -> long_df
        errors = []
        for scenario in present_scenarios:
            try:
                per_value = read_station_scenario(path, scenario, args.include_wtl)
            except Exception as e:
                errors.append(f"{scenario}: {e}")
                continue
            for value_col, long_df in per_value.items():
                station_value_data.setdefault(value_col, {})[scenario] = long_df
                long_df2 = long_df.copy()
                long_df2.insert(0, "value_col", value_col)
                long_df2.insert(0, "scenario", scenario)
                long_df2.insert(0, "station", station)
                all_annomese.append(long_df2)

                for gruppo in long_df["gruppo"].unique():
                    if gruppo not in groups_seen[long_df.loc[long_df["gruppo"] == gruppo, "gruppo_tipo"].iloc[0]]:
                        gt = long_df.loc[long_df["gruppo"] == gruppo, "gruppo_tipo"].iloc[0]
                        groups_seen[gt].append(gruppo)

        if not station_value_data:
            print(f"FALLITO ({'; '.join(errors[:2]) if errors else 'nessun dato'})")
            continue

        # Trend complessivo e per-mese, per ogni value_col/scenario/gruppo
        for value_col, scen_dict in station_value_data.items():
            for scenario, long_df in scen_dict.items():
                for (gruppo_tipo, gruppo), sub in long_df.groupby(["gruppo_tipo", "gruppo"], observed=True):
                    trend = compute_trend(sub["anno"].values, sub["mese"].values, sub["media"].values, args.min_points)
                    all_trend_overall.append({
                        "station": station, "scenario": scenario, "value_col": value_col,
                        "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, **trend,
                    })
                    for mese, sub_m in sub.groupby("mese"):
                        anno_arr = sub_m["anno"].values
                        mese_arr = sub_m["mese"].values
                        media_arr = sub_m["media"].values
                        # trend per singolo mese: x = anno (non serve la frazione mensile)
                        t = compute_trend(anno_arr, np.full_like(anno_arr, 6), media_arr, max(3, args.min_points // 2))
                        all_trend_permese.append({
                            "station": station, "scenario": scenario, "value_col": value_col,
                            "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, "mese": int(mese),
                            "mese_nome": MESI_NOMI[int(mese) - 1], **t,
                        })

                    if not args.skip_changepoint:
                        cp = compute_changepoint(sub["anno"].values, sub["mese"].values, sub["media"].values, args.min_points)
                        all_changepoint.append({
                            "station": station, "scenario": scenario, "value_col": value_col,
                            "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, **cp,
                        })

                    pc = compute_period_comparison(sub["anno"].values, sub["media"].values, args.period_years)
                    all_period_comparison.append({
                        "station": station, "scenario": scenario, "value_col": value_col,
                        "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, **pc,
                    })

        # Grafici per stazione
        plotted = 0
        if not args.skip_station_plots:
            for value_col, scen_dict in station_value_data.items():
                for gruppo_tipo, default_order in [
                    ("fascia_oraria", FASCIA_ORDER_FALLBACK),
                    ("turno_stagionale", None),
                ]:
                    order = [g for g in groups_seen[gruppo_tipo] if g] if default_order is None else \
                        [g for g in default_order if g in groups_seen[gruppo_tipo]] or groups_seen[gruppo_tipo]
                    scen_filtered = {s: df[df["gruppo_tipo"] == gruppo_tipo] for s, df in scen_dict.items()}
                    if not order or all(df.empty for df in scen_filtered.values()):
                        continue
                    ok = plot_station_grouping(
                        station, gruppo_tipo, scen_filtered, order, value_col,
                        plots_station_dir, args.dpi, formats, args.min_points,
                    )
                    plotted += int(ok)

        # Grafici di confronto scenari (storico vs rcp45 vs rcp85), per mese
        plotted_scen = 0
        if not args.skip_scenario_comparison:
            for value_col, scen_dict in station_value_data.items():
                for gruppo_tipo, default_order in [
                    ("fascia_oraria", FASCIA_ORDER_FALLBACK),
                    ("turno_stagionale", None),
                ]:
                    order = [g for g in groups_seen[gruppo_tipo] if g] if default_order is None else \
                        [g for g in default_order if g in groups_seen[gruppo_tipo]] or groups_seen[gruppo_tipo]
                    scen_filtered = {s: df[df["gruppo_tipo"] == gruppo_tipo] for s, df in scen_dict.items()}
                    if not order or all(df.empty for df in scen_filtered.values()):
                        continue
                    ok = plot_scenario_climatology_comparison(
                        station, gruppo_tipo, scen_filtered, order, value_col,
                        plots_scenario_dir, args.dpi, formats,
                    )
                    plotted_scen += int(ok)

        suffix = f", {plotted_scen} confronto scenari" if not args.skip_scenario_comparison else ""
        print(f"OK ({len(station_value_data)} variabili, {plotted} grafici{suffix})")

    if not all_annomese:
        log.error("Nessun dato elaborato: controlla input_dir e --scenarios.")
        sys.exit(1)

    # ---- Salvataggio tabelle ----
    annomese_df = pd.concat(all_annomese, ignore_index=True)
    annomese_df.to_csv(tables_dir / "media_annomese.csv", index=False)

    clim_df = (
        annomese_df.groupby(["station", "scenario", "value_col", "gruppo_tipo", "gruppo", "mese"])["media"]
        .agg(media_climatologica="mean", deviazione_standard="std", n_anni="count")
        .reset_index()
    )
    clim_df["mese_nome"] = clim_df["mese"].apply(lambda m: MESI_NOMI[m - 1])
    clim_df.to_csv(tables_dir / "media_mensile_climatologica.csv", index=False)

    trend_overall_df = pd.DataFrame(all_trend_overall)
    trend_overall_df.to_csv(tables_dir / "trend_complessivo.csv", index=False)

    trend_permese_df = pd.DataFrame(all_trend_permese)
    trend_permese_df.to_csv(tables_dir / "trend_per_mese.csv", index=False)

    changepoint_df = pd.DataFrame(all_changepoint)
    if not changepoint_df.empty:
        changepoint_df.to_csv(tables_dir / "changepoint_pettitt.csv", index=False)

    period_df = pd.DataFrame(all_period_comparison)
    if not period_df.empty:
        period_df.to_csv(tables_dir / "confronto_periodi.csv", index=False)

    log.info(f"Tabelle salvate in: {tables_dir}")

    # ---- Export riepilogativo in un unico Excel multi-foglio ----
    if not args.skip_excel_export:
        excel_path = tables_dir / "riepilogo_analisi.xlsx"
        try:
            with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
                clim_df.to_excel(writer, sheet_name="climatologia_mensile", index=False)
                trend_overall_df.to_excel(writer, sheet_name="trend_complessivo", index=False)
                trend_permese_df.to_excel(writer, sheet_name="trend_per_mese", index=False)
                if not changepoint_df.empty:
                    changepoint_df.to_excel(writer, sheet_name="changepoint_pettitt", index=False)
                if not period_df.empty:
                    period_df.to_excel(writer, sheet_name="confronto_periodi", index=False)
                # foglio annomese: puo' essere grande, Excel ha un limite di ~1.048.576 righe
                if len(annomese_df) <= 1_000_000:
                    annomese_df.to_excel(writer, sheet_name="media_annomese", index=False)
                else:
                    log.warning("media_annomese.csv troppo grande per un foglio Excel: escluso dal riepilogo .xlsx (resta nel CSV)")
            log.info(f"Riepilogo Excel salvato in: {excel_path}")
        except Exception as e:
            log.warning(f"Export Excel riepilogativo fallito: {e}")

    # ---- Riepilogo aggregato ----
    if not args.skip_aggregate_plot:
        print()
        log.info("Genero riepilogo aggregato multi-stazione...")
        for value_col in trend_overall_df["value_col"].unique():
            for gruppo_tipo, default_order in [("fascia_oraria", FASCIA_ORDER_FALLBACK), ("turno_stagionale", None)]:
                order = [g for g in groups_seen[gruppo_tipo] if g] if default_order is None else \
                    [g for g in default_order if g in groups_seen[gruppo_tipo]] or groups_seen[gruppo_tipo]
                if not order:
                    continue
                plot_aggregate_boxplot(trend_overall_df, gruppo_tipo, value_col, order,
                                        plots_summary_dir, args.dpi, formats)
        log.info(f"Riepilogo aggregato salvato in: {plots_summary_dir}")

    print()
    print("=" * 60)
    print("RIEPILOGO ANALISI:")
    print(f"  Stazioni elaborate: {len(files)}")
    print(f"  Righe media_annomese.csv: {len(annomese_df)}")
    print(f"  Righe trend_complessivo.csv: {len(trend_overall_df)}")
    print(f"  Tabelle: {tables_dir}")
    if not args.skip_station_plots:
        print(f"  Grafici per stazione: {plots_station_dir}")
    if not args.skip_scenario_comparison:
        print(f"  Confronto scenari (per mese): {plots_scenario_dir}")
    if not args.skip_aggregate_plot:
        print(f"  Riepilogo aggregato: {plots_summary_dir}")
    if not changepoint_df.empty:
        print(f"  Righe changepoint_pettitt.csv: {len(changepoint_df)}")
    if not period_df.empty:
        print(f"  Righe confronto_periodi.csv: {len(period_df)}")
    if not args.skip_excel_export:
        print(f"  Riepilogo Excel: {tables_dir / 'riepilogo_analisi.xlsx'}")
    print("=" * 60)
    log.info("Analisi completata!")


if __name__ == "__main__":
    main()
