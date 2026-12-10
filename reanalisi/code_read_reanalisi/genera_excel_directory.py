#!/usr/bin/env python3
"""
genera_excel_directory.py - Genera un file Excel per stazione (un solo foglio)
leggendo direttamente tutti i file presenti in una directory (NetCDF e/o
GRIB2), SENZA passare da air_names.csv/process_air_names.py.

Il tipo di file (--file-type) puo' essere:
  auto     rileva automaticamente NetCDF vs GRIB2 per ogni file (default)
  netcdf   forza la lettura come NetCDF
  grib2    forza la lettura come GRIB2 (richiede 'cdo' nel PATH, usato per
           convertire al volo in NetCDF prima di leggere)

Il nome dei file viene interpretato con un pattern fornito come argomento,
usando segnaposto tra < >. Segnaposto supportati:

  <provincia>   nome della stazione/provincia (qualsiasi testo)
  <anno>        anno a 4 cifre (es. 1981)
  <mese>        mese a 2 cifre (es. 01-12)
  <anno_mese>   anno+mese a 6 cifre insieme (es. 198101)
  <variabile>   codice variabile (es. t2m)

Esempi di pattern:
  "<provincia>_<anno>.nc"                     -> Firenze_1981.nc
  "<provincia>_<variabile>_<anno_mese>.nc"     -> Firenze_t2m_198101.nc
  "<provincia>_<anno>_<mese>.nc"               -> Firenze_1981_01.nc

Utilizzo:
  ./genera_excel_directory.py <directory_nc> --pattern "<provincia>_<anno>.nc"

Esempi:
  ./genera_excel_directory.py dati_nc --pattern "<provincia>_<anno>.nc"
  ./genera_excel_directory.py dati_nc --pattern "<provincia>_<anno>.nc" \
      --station Firenze --station Pisa --overwrite
  ./genera_excel_directory.py dati_nc --pattern "<provincia>_<anno>.nc" \
      --sheet-name dati --output-dir excel_output

  # file GRIB2 (anche con estensione .nc "travestita"), conversione al volo
  ./genera_excel_directory.py dati_grib --pattern "<provincia>_<anno>.nc" \
      --file-type grib2 --variable 2t

Requisiti: pandas, openpyxl, netCDF4 (pip install netCDF4 --break-system-packages)
Per leggere file GRIB2: 'cdo' nel PATH (sudo apt-get install cdo)
"""

import argparse
import getpass
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

try:
    import netCDF4
except ImportError:
    print(
        "Errore: il modulo 'netCDF4' non e' installato.\n"
        "Installalo con: pip install netCDF4 --break-system-packages",
        file=sys.stderr,
    )
    sys.exit(1)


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


log = logging.getLogger("genera_excel_directory")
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
# PATTERN NOME FILE -> REGEX
# ============================================================

PLACEHOLDER_REGEX = {
    "provincia": r"(?P<provincia>.+)",
    "anno": r"(?P<anno>\d{4})",
    "mese": r"(?P<mese>\d{2})",
    "anno_mese": r"(?P<anno_mese>\d{6})",
    "variabile": r"(?P<variabile>[A-Za-z0-9]+)",
}


def compile_pattern(pattern: str):
    """Converte un pattern tipo '<provincia>_<anno>.nc' in una regex con
    gruppi nominati, e restituisce (regex_compilata, lista_nomi_gruppi).
    Supporta anche '*' come carattere jolly (parte variabile ignorata)."""
    parts = re.split(r"(<\w+>|\*)", pattern)
    regex_pieces = []
    group_names = []
    for part in parts:
        if part == "*":
            regex_pieces.append(".*")
            continue
        m = re.match(r"^<(\w+)>$", part)
        if m:
            name = m.group(1)
            if name not in PLACEHOLDER_REGEX:
                valid = ", ".join(f"<{k}>" for k in PLACEHOLDER_REGEX)
                raise ValueError(f"segnaposto sconosciuto <{name}>. Validi: {valid}")
            if name in group_names:
                raise ValueError(f"segnaposto <{name}> ripetuto piu' volte nel pattern")
            regex_pieces.append(PLACEHOLDER_REGEX[name])
            group_names.append(name)
        elif part:
            regex_pieces.append(re.escape(part))

    if "provincia" not in group_names:
        raise ValueError("il pattern deve contenere almeno il segnaposto <provincia>")
    if not ({"anno", "anno_mese"} & set(group_names)):
        raise ValueError("il pattern deve contenere <anno> o <anno_mese> per poter ordinare la serie nel tempo")

    regex_str = "^" + "".join(regex_pieces) + "$"
    return re.compile(regex_str), group_names


def sort_key(match_groups: dict) -> str:
    """Chiave di ordinamento cronologico a partire dai gruppi estratti."""
    if "anno_mese" in match_groups:
        return match_groups["anno_mese"]
    anno = match_groups["anno"]
    mese = match_groups.get("mese", "01")
    return f"{anno}{mese}"


# ============================================================
# CARICO MACCHINA E PRIORITA' (stesso approccio degli altri script)
# ============================================================

def wait_for_load(max_load: float, check_interval: int, throttle: bool) -> None:
    if not throttle:
        return
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return
    waited = 0
    warned = False
    while load1 > max_load:
        if not warned:
            log.warning(f"Carico macchina alto (loadavg={load1:.2f} > max={max_load}), attendo...")
            warned = True
        time.sleep(check_interval)
        waited += check_interval
        load1 = os.getloadavg()[0]
    if waited > 0:
        log.info(f"Carico rientrato (loadavg={load1:.2f}), riprendo (atteso {waited}s)")


def lower_own_priority(nice_level: int) -> None:
    try:
        os.nice(nice_level)
    except (OSError, AttributeError):
        pass


# ============================================================
# LETTURA NETCDF -> SERIE PANDAS
# ============================================================

def pick_data_variable(ds: "netCDF4.Dataset", preferred: str):
    if preferred in ds.variables:
        return preferred
    skip = {"time", "lat", "latitude", "lon", "longitude", "rotated_pole", "rlat", "rlon"}
    for name, var in ds.variables.items():
        if name in skip:
            continue
        if "time" in var.dimensions:
            return name
    return None


def robust_num2date(values, units: str, calendar: str):
    """Chiama netCDF4.num2date in modo compatibile con versioni diverse di
    netCDF4/cftime: alcune versioni piu' vecchie non accettano gli argomenti
    only_use_cftime_datetimes/only_use_python_datetimes. Converte comunque
    il risultato in oggetti pandas.Timestamp, anche se num2date restituisce
    oggetti cftime invece di datetime.datetime standard."""
    try:
        times = netCDF4.num2date(
            values, units=units, calendar=calendar,
            only_use_cftime_datetimes=False, only_use_python_datetimes=True,
        )
    except TypeError:
        times = netCDF4.num2date(values, units=units, calendar=calendar)

    def to_timestamp(t):
        if isinstance(t, pd.Timestamp):
            return t
        if hasattr(t, "isoformat"):
            try:
                return pd.Timestamp(t.isoformat())
            except (ValueError, TypeError):
                pass
        return pd.Timestamp(str(t))

    return [to_timestamp(t) for t in np.asarray(times).ravel()]


def read_nc_series(path: Path, variable: str) -> pd.Series:
    with netCDF4.Dataset(path) as ds:
        if "time" not in ds.variables:
            raise ValueError("variabile 'time' assente nel file")
        time_var = ds.variables["time"]
        times = robust_num2date(
            time_var[:], time_var.units, getattr(time_var, "calendar", "standard"),
        )
        var_name = pick_data_variable(ds, variable)
        if var_name is None:
            raise ValueError(f"nessuna variabile dati trovata (attesa: {variable})")
        values = ds.variables[var_name][:]
        values = values.squeeze()

    series = pd.Series(values, index=pd.DatetimeIndex(times), name=variable)
    if series.notna().any() and series.mean() > 100:
        series = series - 273.15  # Kelvin -> Celsius
    return series


# ============================================================
# RILEVAZIONE FORMATO E CONVERSIONE GRIB2 -> NETCDF
# ============================================================

def detect_file_type(path: Path) -> str:
    """Rileva 'grib2' o 'netcdf' leggendo i primi byte del file (i "magic
    bytes"), indipendentemente dall'estensione (utile per .nc che in realta'
    sono GRIB2, come capita quando cdo non converte esplicitamente)."""
    try:
        with open(path, "rb") as f:
            header = f.read(8)
    except OSError:
        return "netcdf"  # lascia che l'errore emerga piu' avanti, in lettura

    if header[:4] == b"GRIB":
        return "grib2"
    # NetCDF classic ("CDF\x01"/"CDF\x02") o NetCDF4/HDF5 (firma HDF5)
    if header[:3] == b"CDF" or header[:8] == b"\x89HDF\r\n\x1a\n":
        return "netcdf"
    return "netcdf"  # sconosciuto: tenta comunque come netcdf, l'errore sara' chiaro


def convert_grib_to_netcdf(path: Path, conv_dir: Path) -> Path:
    """Converte un file GRIB2 in NetCDF via 'cdo -f nc copy', in un file
    temporaneo separato. Solleva un errore chiaro se cdo non e' disponibile
    o la conversione fallisce."""
    if not shutil.which("cdo"):
        raise RuntimeError(
            "file GRIB2 ma 'cdo' non e' disponibile nel PATH "
            "(installa con: sudo apt-get install cdo)"
        )
    out_path = conv_dir / f"{path.stem}__conv.nc"
    cmd = ["cdo", "-s", "-f", "nc", "copy", str(path), str(out_path)]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if result.returncode != 0 or not out_path.is_file():
        msg = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "errore sconosciuto"
        raise RuntimeError(f"conversione GRIB2->NetCDF fallita (cdo): {msg}")
    return out_path


def read_series_any(path: Path, variable: str, file_type_mode: str, conv_dir: Path) -> pd.Series:
    """Legge la serie da un file NetCDF o GRIB2 (con conversione al volo),
    a seconda di --file-type ('auto', 'netcdf', 'grib2')."""
    actual_type = file_type_mode if file_type_mode != "auto" else detect_file_type(path)

    if actual_type == "grib2":
        converted = convert_grib_to_netcdf(path, conv_dir)
        try:
            return read_nc_series(converted, variable)
        finally:
            converted.unlink(missing_ok=True)

    return read_nc_series(path, variable)


# ============================================================
# FASCIA ORARIA (variabile categorica con etichette)
# ============================================================

def parse_fascia_spec(edges_str: str, labels_str: str):
    edges = [int(x.strip()) for x in edges_str.split(",")]
    labels = [x.strip() for x in labels_str.split(",")]
    if len(edges) != len(labels) + 1:
        raise ValueError(
            f"servono N+1 estremi per N etichette (dati: {len(edges)} estremi, {len(labels)} etichette)"
        )
    if edges != sorted(edges):
        raise ValueError("gli estremi delle fasce orarie devono essere crescenti")
    return edges, labels


def add_fascia_oraria(df: pd.DataFrame, edges, labels) -> pd.DataFrame:
    hours = df["datetime"].dt.hour
    fascia = pd.cut(hours, bins=edges, right=False, labels=labels, include_lowest=True)
    df.insert(1, "fascia_oraria", pd.Categorical(fascia, categories=labels, ordered=True))
    return df


# ============================================================
# TURNI STAGIONALI (colonne booleane per ciascun turno da 8 ore)
# ============================================================

DEFAULT_SUMMER_SHIFTS = "2-10,3-11,4-12,5-13,6-14,7-15,8-16"
DEFAULT_WINTER_SHIFTS = "2-10,4-12,5-13,6-14,7-15,8-16,9-17"
DEFAULT_SUMMER_MONTHS = "4-10"


def parse_shift_list(spec: str):
    """'3-11,4-12,...' -> [(3,11), (4,12), ...]. Valida che inizio < fine e che
    la durata (fine-inizio, estremo superiore escluso) non superi le 8 ore."""
    shifts = []
    for token in spec.split(","):
        token = token.strip()
        m = re.match(r"^(\d{1,2})-(\d{1,2})$", token)
        if not m:
            raise ValueError(f"turno non valido: '{token}' (atteso formato 'inizio-fine', es. '3-11')")
        start, end = int(m.group(1)), int(m.group(2))
        if not (0 <= start < end <= 24):
            raise ValueError(f"turno non valido: '{token}' (inizio deve essere < fine, entrambi 0-24)")
        if end - start > 8:
            raise ValueError(f"turno non valido: '{token}' (durata {end - start}h supera il massimo di 8 ore)")
        shifts.append((start, end))
    return shifts


def parse_month_range(spec: str):
    m = re.match(r"^(\d{1,2})-(\d{1,2})$", spec.strip())
    if not m:
        raise ValueError(f"intervallo mesi non valido: '{spec}' (atteso 'inizio-fine', es. '4-10')")
    start, end = int(m.group(1)), int(m.group(2))
    if not (1 <= start <= 12 and 1 <= end <= 12):
        raise ValueError(f"intervallo mesi non valido: '{spec}' (i mesi devono essere 1-12)")
    if start <= end:
        return set(range(start, end + 1))
    return set(range(start, 13)) | set(range(1, end + 1))


def add_turni_stagionali(df: pd.DataFrame, summer_shifts, winter_shifts, summer_months) -> pd.DataFrame:
    months = df["datetime"].dt.month
    hours = df["datetime"].dt.hour
    is_summer = months.isin(summer_months)

    label_seasons = defaultdict(set)
    ordered_labels = []
    for start, end in summer_shifts:
        lbl = f"{start}-{end}"
        label_seasons[lbl].add("estate")
        if lbl not in ordered_labels:
            ordered_labels.append(lbl)
    for start, end in winter_shifts:
        lbl = f"{start}-{end}"
        label_seasons[lbl].add("inverno")
        if lbl not in ordered_labels:
            ordered_labels.append(lbl)

    insert_pos = df.columns.get_loc("fascia_oraria") + 1 if "fascia_oraria" in df.columns else 1
    season_of_row = pd.Series(np.where(is_summer, "estate", "inverno"), index=df.index)

    for i, lbl in enumerate(ordered_labels):
        start, end = (int(x) for x in lbl.split("-"))
        in_hour_range = (hours >= start) & (hours < end)
        in_season = season_of_row.isin(label_seasons[lbl])
        df.insert(insert_pos + i, lbl, (in_hour_range & in_season))

    return df


# ============================================================
# INDICI WTL (Work Time Loss) DA TEMPERATURA ARIA
# ============================================================

def add_wtl_columns(df: pd.DataFrame, value_col: str) -> pd.DataFrame:
    """Aggiunge tre colonne calcolate dalla temperatura (value_col, in °C),
    subito accanto ad essa: UP_airTI_WTL, mean_airTI_WTL, LP_airTI_WTL."""
    tair = df[value_col]

    up = (68.127638 - 6.020764 * tair + 0.161794 * tair**2 - 0.000382 * tair**3) - 9.4
    mean = (42.385043 - 4.134546 * tair + 0.130371 * tair**2 - 0.000531 * tair**3) - 7.1
    lp = (16.642447 - 2.248328 * tair + 0.098947 * tair**2 - 0.000679 * tair**3) - 2.6

    pos = df.columns.get_loc(value_col) + 1
    df.insert(pos, "UP_airTI_WTL", up)
    df.insert(pos + 1, "mean_airTI_WTL", mean)
    df.insert(pos + 2, "LP_airTI_WTL", lp)
    return df


# ============================================================
# SCANSIONE DIRECTORY
# ============================================================

def scan_directory(input_dir: Path, regex: "re.Pattern"):
    """Restituisce {stazione: [(chiave_ordinamento, path), ...]} e la lista
    dei file che non corrispondono al pattern."""
    stations = defaultdict(list)
    unmatched = []

    for f in sorted(input_dir.glob("*.nc")):
        m = regex.match(f.name)
        if not m:
            unmatched.append(str(f))
            continue
        groups = m.groupdict()
        station = groups["provincia"]
        stations[station].append((sort_key(groups), f))

    for station in stations:
        stations[station].sort(key=lambda t: t[0])

    return stations, unmatched


# ============================================================
# ARGOMENTI
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Genera un Excel (foglio singolo) per stazione, leggendo direttamente "
                     "una directory di .nc con un pattern di nome file parametrico.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input_dir", help="Directory contenente i file .nc")
    parser.add_argument("--pattern", required=True,
                         help="Pattern del nome file, es. '<provincia>_<anno>.nc'. "
                              "Segnaposto validi: <provincia> <anno> <mese> <anno_mese> <variabile>")
    parser.add_argument("--output-dir", default="excel_output",
                         help="Directory di output per i file Excel (default: excel_output)")
    parser.add_argument("--sheet-name", default="dati",
                         help="Nome dell'unico foglio Excel prodotto (default: dati)")
    parser.add_argument("--variable", default="T_2M", help="Nome variabile dati (default: T_2M)")
    parser.add_argument("--file-type", choices=["auto", "netcdf", "grib2"], default="auto",
                         help="Formato dei file: auto (rileva da solo, default), netcdf, o grib2 "
                              "(richiede 'cdo' nel PATH per la conversione al volo)")
    parser.add_argument("--station", action="append", default=None,
                         help="Elabora solo la/le stazione/i indicata/e (ripetibile). Default: tutte")
    parser.add_argument("--overwrite", action="store_true",
                         help="Sovrascrive i file Excel gia' esistenti (default: li salta)")

    parser.add_argument("--no-fascia-oraria", action="store_true",
                         help="Non aggiungere la colonna categorica 'fascia_oraria'")
    parser.add_argument("--fascia-edges", default="0,6,12,18,24",
                         help="Estremi orari delle fasce (default: 0,6,12,18,24)")
    parser.add_argument("--fascia-labels", default="Notte (00-05),Mattina (06-11),Pomeriggio (12-17),Sera (18-23)",
                         help="Etichette delle fasce, coerenti con --fascia-edges")

    parser.add_argument("--no-turni-stagionali", action="store_true",
                         help="Non aggiungere le colonne booleane per i turni stagionali")
    parser.add_argument("--turni-estate", default=DEFAULT_SUMMER_SHIFTS,
                         help=f"Turni usati in estate (default: {DEFAULT_SUMMER_SHIFTS})")
    parser.add_argument("--turni-inverno", default=DEFAULT_WINTER_SHIFTS,
                         help=f"Turni usati in inverno (default: {DEFAULT_WINTER_SHIFTS})")
    parser.add_argument("--mesi-estate", default=DEFAULT_SUMMER_MONTHS,
                         help=f"Intervallo mesi estate (default: {DEFAULT_SUMMER_MONTHS})")

    parser.add_argument("--no-wtl", action="store_true",
                         help="Non aggiungere le colonne UP_airTI_WTL/mean_airTI_WTL/LP_airTI_WTL")

    parser.add_argument("--max-load", type=float, default=None,
                         help="Soglia loadavg oltre la quale si attende (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30,
                         help="Secondi tra un controllo del carico e il successivo (default: 30)")
    parser.add_argument("--nice-level", type=int, default=10,
                         help="Livello nice del processo, 0-19 (default: 10)")
    parser.add_argument("--no-throttle", action="store_true",
                         help="Disattiva controllo carico e nice")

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

    try:
        regex, group_names = compile_pattern(args.pattern)
    except ValueError as e:
        log.error(f"Pattern non valido: {e}")
        sys.exit(1)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    throttle = not args.no_throttle
    max_load = args.max_load if args.max_load is not None else (os.cpu_count() or 4)
    if throttle:
        lower_own_priority(args.nice_level)

    fascia_enabled = not args.no_fascia_oraria
    if fascia_enabled:
        try:
            fascia_edges, fascia_labels = parse_fascia_spec(args.fascia_edges, args.fascia_labels)
        except ValueError as e:
            log.error(f"Specifica fasce orarie non valida: {e}")
            sys.exit(1)

    turni_enabled = not args.no_turni_stagionali
    if turni_enabled:
        try:
            summer_shifts = parse_shift_list(args.turni_estate)
            winter_shifts = parse_shift_list(args.turni_inverno)
            summer_months = parse_month_range(args.mesi_estate)
        except ValueError as e:
            log.error(f"Specifica turni stagionali non valida: {e}")
            sys.exit(1)

    wtl_enabled = not args.no_wtl

    print_header("GENERAZIONE EXCEL (FOGLIO SINGOLO) DA DIRECTORY")
    log.info(f"Directory .nc: {input_dir}")
    log.info(f"Pattern: {args.pattern}  (gruppi: {group_names})")
    log.info(f"Directory output: {output_dir}")
    log.info(f"Foglio: '{args.sheet_name}'  |  Variabile: {args.variable}  |  Tipo file: {args.file_type}")
    if throttle:
        log.info(f"Throttling attivo: max-load={max_load}, nice={args.nice_level}, check-interval={args.check_interval}s")
    if fascia_enabled:
        log.info(f"Fasce orarie: {list(zip(fascia_labels, zip(fascia_edges[:-1], fascia_edges[1:])))}")
    else:
        log.info("Colonna fascia_oraria disattivata")
    if turni_enabled:
        log.info(f"Turni stagionali: estate={summer_shifts}, inverno={winter_shifts}")
    else:
        log.info("Colonne turni stagionali disattivate")
    if wtl_enabled:
        log.info("Colonne WTL (UP/mean/LP_airTI_WTL) attive")
    else:
        log.info("Colonne WTL disattivate (--no-wtl)")
    print()

    conv_dir = Path(tempfile.mkdtemp(prefix="genera_excel_grib_"))

    stations, unmatched = scan_directory(input_dir, regex)

    if unmatched:
        log.warning(f"{len(unmatched)} file non corrispondono al pattern, ignorati (primi 5):")
        for p in unmatched[:5]:
            print(f"    {p}")

    if not stations:
        log.error("Nessun file .nc corrisponde al pattern indicato.")
        sys.exit(1)

    station_names = sorted(stations.keys())
    if args.station:
        wanted = set(args.station)
        station_names = [s for s in station_names if s in wanted]
        missing = wanted - set(station_names)
        if missing:
            log.warning(f"Stazioni richieste ma non trovate: {sorted(missing)}")

    log.info(f"Stazioni da elaborare: {len(station_names)}")
    print()

    summary_rows = []
    ok_count = fail_count = skip_count = 0

    for i, station in enumerate(station_names, start=1):
        out_path = output_dir / f"{station}.xlsx"

        if out_path.exists() and not args.overwrite:
            print(f"[{i}/{len(station_names)}] {station}... SALTATO (esiste gia', usa --overwrite)")
            skip_count += 1
            summary_rows.append([station, "SALTATO", "", ""])
            continue

        wait_for_load(max_load, args.check_interval, throttle)
        print(f"[{i}/{len(station_names)}] {station}... ", end="")

        series_parts = []
        errors = []
        for _, path in stations[station]:
            try:
                series_parts.append(read_series_any(path, args.variable, args.file_type, conv_dir))
            except Exception as e:
                errors.append(f"{path.name}: {e}")

        if not series_parts:
            print("FALLITO (nessun dato leggibile)")
            for err in errors[:3]:
                log.error(f"  {err}")
            fail_count += 1
            summary_rows.append([station, "ERRORE", "", "; ".join(errors[:3])])
            continue

        full_series = pd.concat(series_parts).sort_index()
        full_series = full_series[~full_series.index.duplicated(keep="first")]

        df = full_series.reset_index()
        df.columns = ["datetime", f"{args.variable}_C"]
        if fascia_enabled:
            df = add_fascia_oraria(df, fascia_edges, fascia_labels)
        if turni_enabled:
            df = add_turni_stagionali(df, summer_shifts, winter_shifts, summer_months)
        if wtl_enabled:
            df = add_wtl_columns(df, f"{args.variable}_C")

        try:
            with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
                df.to_excel(writer, sheet_name=args.sheet_name, index=False)
        except Exception as e:
            print("FALLITO (scrittura Excel)")
            log.error(f"Scrittura Excel fallita per {station}: {e}")
            fail_count += 1
            summary_rows.append([station, "ERRORE_EXCEL", "", str(e)])
            continue

        print(f"OK ({len(df)}h)")
        if errors:
            log.warning(f"  {len(errors)} file non leggibili per {station} (primi 3): {errors[:3]}")
        ok_count += 1
        summary_rows.append([station, "OK", f"{len(df)}h", "; ".join(errors[:3])])

    summary_df = pd.DataFrame(summary_rows, columns=["stazione", "stato", "dettaglio", "errori"])
    summary_path = output_dir / "riepilogo_excel.csv"
    summary_df.to_csv(summary_path, index=False)

    shutil.rmtree(conv_dir, ignore_errors=True)

    print()
    print("=" * 60)
    print("RIEPILOGO:")
    print(f"  Completati: {ok_count}")
    print(f"  Falliti:    {fail_count}")
    print(f"  Saltati:    {skip_count}")
    print(f"  Riepilogo salvato in: {summary_path}")
    print("=" * 60)
    log.info("Generazione Excel completata!")


if __name__ == "__main__":
    main()
