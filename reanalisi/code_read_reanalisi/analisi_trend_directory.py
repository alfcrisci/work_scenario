#!/usr/bin/env python3
"""
analisi_trend_directory.py - Legge tutti i file Excel per stazione prodotti da
genera_excel_directory.py (UN SOLO foglio, es. 'dati', nessuna distinzione di
scenario) e calcola:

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

Questa e' la versione "generica" (foglio singolo) di analisi_trend_excel.py,
pensata per l'output di genera_excel_directory.py / avvia_files.py. Se i
tuoi Excel hanno invece 3 fogli (storico/rcp45/rcp85, da genera_serie_excel.py
/ avvia_batch.py) usa analisi_trend_excel.py.

Utilizzo:
  ./analisi_trend_directory.py excel_output [opzioni]

Esempi:
  ./analisi_trend_directory.py excel_output
  ./analisi_trend_directory.py excel_output --sheet-name dati
  ./analisi_trend_directory.py excel_output --station Firenze --station Pisa
  ./analisi_trend_directory.py excel_output --include-wtl
  ./analisi_trend_directory.py excel_output --skip-station-plots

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


log = logging.getLogger("analisi_trend_directory")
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

SERIES_COLOR = "#2E4E6E"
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


def read_station_sheet(path: Path, sheet_name: str, include_wtl: bool):
    """Legge l'unico foglio di un file stazione e restituisce, per ciascuna
    colonna valore analizzata, la tabella lunga anno-mese."""
    df = pd.read_excel(path, sheet_name=sheet_name, engine="openpyxl")
    if "datetime" not in df.columns:
        raise ValueError(f"colonna 'datetime' assente nel foglio '{sheet_name}'")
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
    usando l'anno decimale come tempo. Destagionalizza (sottrae la media
    climatologica per mese calcolata sulla stessa serie) quando la serie
    copre piu' di un mese, per evitare la distorsione sistematica della
    pendenza dovuta alla correlazione tra ciclo stagionale e tempo."""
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
# GRAFICI PER STAZIONE
# ============================================================

def plot_station_grouping(station: str, gruppo_tipo: str, long_df: pd.DataFrame, groups_order: list,
                           value_col: str, out_dir: Path, dpi: int, formats: list, min_points: int):
    """Un file per stazione: pannelli per ciascun gruppo (fascia o turno),
    serie temporale con retta di trend OLS sovrapposta e annotazione."""
    n_groups = len(groups_order)
    ncols = 2 if gruppo_tipo == "fascia_oraria" else 4
    nrows = int(np.ceil(n_groups / ncols))

    fig, axes = plt.subplots(nrows, ncols, figsize=(4.6 * ncols, 3.0 * nrows), squeeze=False)
    axes_flat = axes.flatten()

    any_data = False
    for i, gruppo in enumerate(groups_order):
        ax = axes_flat[i]
        sub = long_df[long_df["gruppo"] == gruppo]
        if sub.empty:
            ax.set_visible(False)
            continue

        any_data = True
        x = sub["anno"].values + (sub["mese"].values - 0.5) / 12.0
        y = sub["media"].values
        order = np.argsort(x)
        x, y = x[order], y[order]
        mese_sorted = sub["mese"].values[order]

        ax.plot(x, y, marker="o", markersize=2, linewidth=0.7, alpha=0.6, color=SERIES_COLOR)

        if len(y) >= min_points:
            clim_per_mese = pd.Series(y).groupby(mese_sorted).transform("mean").values
            y_anom = y - clim_per_mese
            res = scipy_stats.linregress(x, y_anom)
            x_line = np.array([x.min(), x.max()])
            y_line = y.mean() + res.slope * (x_line - x.mean())
            ax.plot(x_line, y_line, linestyle="-", linewidth=3.2, color="white", solid_capstyle="round", zorder=4)
            ax.plot(x_line, y_line, linestyle="--", linewidth=1.8, color="#B23A3A", zorder=5)
            stars = significance_stars(res.pvalue)
            ax.text(
                0.02, 0.95, f"{res.slope:+.4f}/anno {stars}",
                transform=ax.transAxes, fontsize=7.5, color="#B23A3A", va="top", fontweight="bold",
            )

        ax.set_title(str(gruppo), fontsize=9)
        ax.set_ylabel(value_col)

    for j in range(n_groups, len(axes_flat)):
        axes_flat[j].set_visible(False)

    if not any_data:
        plt.close(fig)
        return False

    fig.suptitle(f"{station} — {value_col} — {gruppo_tipo.replace('_', ' ')}", fontsize=11, y=1.05)

    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"{station}_{value_col}_{gruppo_tipo}"
    save_figure(fig, base, dpi, formats)
    plt.close(fig)
    return True


# ============================================================
# RIEPILOGO AGGREGATO (BOXPLOT MULTI-STAZIONE)
# ============================================================

def plot_aggregate_boxplot(trend_df: pd.DataFrame, gruppo_tipo: str, value_col: str,
                            groups_order: list, out_dir: Path, dpi: int, formats: list):
    """Boxplot della distribuzione (su tutte le stazioni) della pendenza di
    Sen per ciascun gruppo."""
    sub = trend_df[(trend_df["gruppo_tipo"] == gruppo_tipo) & (trend_df["value_col"] == value_col)]
    sub = sub.dropna(subset=["sen_slope_per_anno"])
    if sub.empty:
        return False

    n_groups = len(groups_order)
    fig, ax = plt.subplots(figsize=(1.1 * n_groups + 2, 4.5))

    data = [sub[sub["gruppo"] == g]["sen_slope_per_anno"].values for g in groups_order]
    data_nonempty = [d for d in data if len(d) > 0]
    labels_nonempty = [g for g, d in zip(groups_order, data) if len(d) > 0]
    if not data_nonempty:
        plt.close(fig)
        return False

    try:
        bp = ax.boxplot(data_nonempty, patch_artist=True, showfliers=False, tick_labels=labels_nonempty)
    except TypeError:
        # matplotlib piu' vecchio: il parametro si chiamava 'labels'
        bp = ax.boxplot(data_nonempty, patch_artist=True, showfliers=False, labels=labels_nonempty)
    for patch in bp["boxes"]:
        patch.set_facecolor(SERIES_COLOR)
        patch.set_alpha(0.6)
    for median in bp["medians"]:
        median.set_color("black")

    ax.axhline(0, color="gray", linewidth=0.8, linestyle=":")
    ax.set_xticklabels(labels_nonempty, rotation=20, ha="right")
    ax.set_ylabel(f"Pendenza di Sen ({value_col} / anno)")
    ax.set_title(f"Distribuzione dei trend su tutte le stazioni — {gruppo_tipo.replace('_', ' ')} — {value_col}")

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
        description="Climatologia, serie anno-mese e trend (OLS + Mann-Kendall/Sen) da Excel per "
                     "stazione a foglio singolo (output di genera_excel_directory.py).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input_dir", help="Directory con i file .xlsx per stazione (es. excel_output)")
    parser.add_argument("--sheet-name", default="dati", help="Nome del foglio da leggere (default: dati)")
    parser.add_argument("--output-dir", default="analisi_trend", help="Directory di output (default: analisi_trend)")
    parser.add_argument("--station", action="append", default=None,
                         help="Elabora solo la/le stazione/i indicata/e (ripetibile). Default: tutte")
    parser.add_argument("--include-wtl", action="store_true",
                         help="Analizza anche le colonne WTL (UP/mean/LP_airTI_WTL), non solo la temperatura")
    parser.add_argument("--min-points", type=int, default=8,
                         help="Numero minimo di punti anno-mese per calcolare un trend (default: 8)")

    parser.add_argument("--skip-station-plots", action="store_true",
                         help="Salta i grafici dettagliati per stazione (solo tabelle + riepilogo aggregato)")
    parser.add_argument("--skip-aggregate-plot", action="store_true",
                         help="Salta il riepilogo aggregato multi-stazione")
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
    tables_dir.mkdir(parents=True, exist_ok=True)

    throttle = not args.no_throttle
    max_load = args.max_load if args.max_load is not None else (os.cpu_count() or 4)
    if throttle:
        lower_own_priority(args.nice_level)

    formats = [f.strip() for f in args.formats.split(",") if f.strip()]

    files = sorted(input_dir.glob("*.xlsx"))
    files = [f for f in files if not f.name.startswith("~$")]
    if args.station:
        wanted = set(args.station)
        files = [f for f in files if f.stem in wanted]

    if not files:
        log.error(f"Nessun file .xlsx trovato in {input_dir}" + (" per le stazioni richieste" if args.station else ""))
        sys.exit(1)

    print_header("ANALISI TREND (FOGLIO SINGOLO) — CLIMATOLOGIA, SERIE ANNO-MESE, OLS + MANN-KENDALL/SEN")
    log.info(f"Directory input: {input_dir}  ({len(files)} stazioni)")
    log.info(f"Foglio: '{args.sheet_name}'")
    log.info(f"Colonne WTL incluse: {args.include_wtl}")
    log.info(f"Grafici per stazione: {'NO' if args.skip_station_plots else 'SI'}  |  Riepilogo aggregato: {'NO' if args.skip_aggregate_plot else 'SI'}")
    print()

    all_annomese = []
    all_trend_overall = []
    all_trend_permese = []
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

        if args.sheet_name not in xl.sheet_names:
            print(f"SALTATO (foglio '{args.sheet_name}' assente; presenti: {xl.sheet_names})")
            continue

        try:
            station_value_data = read_station_sheet(path, args.sheet_name, args.include_wtl)
        except Exception as e:
            print(f"FALLITO ({e})")
            continue

        for value_col, long_df in station_value_data.items():
            long_df2 = long_df.copy()
            long_df2.insert(0, "value_col", value_col)
            long_df2.insert(0, "station", station)
            all_annomese.append(long_df2)

            for gruppo_tipo, gruppo in long_df[["gruppo_tipo", "gruppo"]].drop_duplicates().values:
                if gruppo not in groups_seen[gruppo_tipo]:
                    groups_seen[gruppo_tipo].append(gruppo)

        # Trend complessivo e per-mese
        for value_col, long_df in station_value_data.items():
            for (gruppo_tipo, gruppo), sub in long_df.groupby(["gruppo_tipo", "gruppo"], observed=True):
                trend = compute_trend(sub["anno"].values, sub["mese"].values, sub["media"].values, args.min_points)
                all_trend_overall.append({
                    "station": station, "value_col": value_col,
                    "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, **trend,
                })
                for mese, sub_m in sub.groupby("mese"):
                    anno_arr = sub_m["anno"].values
                    media_arr = sub_m["media"].values
                    t = compute_trend(anno_arr, np.full_like(anno_arr, 6), media_arr, max(3, args.min_points // 2))
                    all_trend_permese.append({
                        "station": station, "value_col": value_col,
                        "gruppo_tipo": gruppo_tipo, "gruppo": gruppo, "mese": int(mese),
                        "mese_nome": MESI_NOMI[int(mese) - 1], **t,
                    })

        # Grafici per stazione
        plotted = 0
        if not args.skip_station_plots:
            for value_col, long_df in station_value_data.items():
                for gruppo_tipo, default_order in [
                    ("fascia_oraria", FASCIA_ORDER_FALLBACK),
                    ("turno_stagionale", None),
                ]:
                    order = [g for g in groups_seen[gruppo_tipo] if g] if default_order is None else \
                        [g for g in default_order if g in groups_seen[gruppo_tipo]] or groups_seen[gruppo_tipo]
                    sub_gt = long_df[long_df["gruppo_tipo"] == gruppo_tipo]
                    if not order or sub_gt.empty:
                        continue
                    ok = plot_station_grouping(
                        station, gruppo_tipo, sub_gt, order, value_col,
                        plots_station_dir, args.dpi, formats, args.min_points,
                    )
                    plotted += int(ok)

        print(f"OK ({len(station_value_data)} variabili, {plotted} grafici)")

    if not all_annomese:
        log.error("Nessun dato elaborato: controlla input_dir e --sheet-name.")
        sys.exit(1)

    # ---- Salvataggio tabelle ----
    annomese_df = pd.concat(all_annomese, ignore_index=True)
    annomese_df.to_csv(tables_dir / "media_annomese.csv", index=False)

    clim_df = (
        annomese_df.groupby(["station", "value_col", "gruppo_tipo", "gruppo", "mese"])["media"]
        .agg(media_climatologica="mean", deviazione_standard="std", n_anni="count")
        .reset_index()
    )
    clim_df["mese_nome"] = clim_df["mese"].apply(lambda m: MESI_NOMI[m - 1])
    clim_df.to_csv(tables_dir / "media_mensile_climatologica.csv", index=False)

    trend_overall_df = pd.DataFrame(all_trend_overall)
    trend_overall_df.to_csv(tables_dir / "trend_complessivo.csv", index=False)

    trend_permese_df = pd.DataFrame(all_trend_permese)
    trend_permese_df.to_csv(tables_dir / "trend_per_mese.csv", index=False)

    log.info(f"Tabelle salvate in: {tables_dir}")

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
    if not args.skip_aggregate_plot:
        print(f"  Riepilogo aggregato: {plots_summary_dir}")
    print("=" * 60)
    log.info("Analisi completata!")


if __name__ == "__main__":
    main()
