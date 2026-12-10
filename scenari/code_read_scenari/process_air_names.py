#!/usr/bin/env python3
"""
process_air_names.py - Elabora in batch tutti i file .nc elencati in air_names.csv

Per ogni riga: copia il file sorgente in una directory temporanea, ricava
anno/mese e scenario (historical/rcp45/rcp85) dal nome file, e lancia
extract_all.sh con il suffisso corretto (es. H_t2m_200008).

Include:
  - controllo del carico macchina (loadavg) prima di ogni file: se supera
    --max-load, lo script attende prima di procedere
  - esecuzione a bassa priorita' (nice/ionice) per non intralciare altri lavori

Utilizzo:
  ./process_air_names.py air_names.csv [opzioni]

Esempi:
  ./process_air_names.py air_names.csv --variable T_2M
  ./process_air_names.py air_names.csv --start 1 --end 12 --dry-run
  ./process_air_names.py air_names.csv --max-load 4 --nice-level 19
"""

import argparse
import csv
import getpass
import grp
import logging
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# ============================================================
# LOGGING
# ============================================================

class ColorFormatter(logging.Formatter):
    COLORS = {
        "INFO": "\033[1;34m",
        "WARNING": "\033[1;33m",
        "ERROR": "\033[1;31m",
    }
    RESET = "\033[0m"

    def format(self, record):
        color = self.COLORS.get(record.levelname, "")
        label = {"INFO": "INFO", "WARNING": "ATTENZIONE", "ERROR": "ERRORE"}.get(
            record.levelname, record.levelname
        )
        prefix = f"{color}[{label}]{self.RESET}" if color else f"[{label}]"
        return f"{prefix} {record.getMessage()}"


log = logging.getLogger("process_air_names")
log.setLevel(logging.INFO)
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(ColorFormatter())
log.addHandler(_handler)


def print_header(title: str) -> None:
    print()
    print("=" * 60)
    print(f"  {title}")
    print("=" * 60)


# ============================================================
# SCENARIO / NOME FILE
# ============================================================

SCENARIO_PREFIX = {"historical": "H", "rcp45": "R45", "rcp85": "R85"}
SCENARIO_RE = re.compile(r"/(historical|rcp45|rcp85)/")
YEARMONTH_RE = re.compile(r"(\d{6})\.nc$")


def parse_scenario_and_date(path: str):
    """Ricava (scenario, anno_mese) dal path/nome file, o (None, None)."""
    filename = os.path.basename(path)
    m_date = YEARMONTH_RE.search(filename)
    m_scn = SCENARIO_RE.search(path)
    yearmonth = m_date.group(1) if m_date else None
    scenario = m_scn.group(1) if m_scn else None
    return scenario, yearmonth


def describe_access(path: str) -> dict:
    """Raccoglie proprietario/gruppo/permessi/leggibilita' di un path per diagnosi."""
    info = {
        "exists": False,
        "readable": False,
        "owner": "?",
        "group": "?",
        "mode": "?",
        "size": None,
        "error": None,
    }
    try:
        st = os.stat(path)
        info["exists"] = True
        info["size"] = st.st_size
        info["mode"] = stat.filemode(st.st_mode)
        try:
            info["owner"] = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            info["owner"] = f"uid={st.st_uid}"
        try:
            info["group"] = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            info["group"] = f"gid={st.st_gid}"
        info["readable"] = os.access(path, os.R_OK)
    except FileNotFoundError:
        info["error"] = "file non trovato"
    except PermissionError as e:
        # A volte anche lo stat() stesso fallisce per permessi sulla
        # directory padre (manca il bit x di attraversamento)
        info["error"] = f"permesso negato anche su stat(): {e}"
    except OSError as e:
        info["error"] = str(e)
    return info


def run_preflight(rows, start, end, total_lines):
    """Controlla la leggibilita' di tutti i file nel range, senza copiare nulla."""
    current_user = getpass.getuser()
    try:
        groups = [g.gr_name for g in grp.getgrall() if current_user in g.gr_mem]
        primary_gid = pwd.getpwnam(current_user).pw_gid
        groups.append(grp.getgrgid(primary_gid).gr_name)
    except Exception:
        groups = []

    log.info(f"Preflight: utente corrente = {current_user}, gruppi = {sorted(set(groups))}")
    print()

    problems = []
    checked = 0
    for current, row in enumerate(rows, start=1):
        if current < start or current > end:
            continue
        if len(row) < 2 or not row[1].strip():
            continue
        path = row[1].strip()
        checked += 1
        info = describe_access(path)
        if not info["readable"]:
            problems.append((current, path, info))

    if not problems:
        log.info(f"Preflight OK: tutti i {checked} file controllati sono leggibili.")
        return

    log.warning(f"Preflight: {len(problems)} file su {checked} NON sono leggibili:\n")
    print(f"{'riga':>5}  {'permessi':<11} {'proprietario':<15} {'gruppo':<15} {'dimensione':>10}  file")
    print("-" * 100)
    for current, path, info in problems:
        size = info["size"] if info["size"] is not None else "-"
        print(f"{current:>5}  {info['mode']:<11} {info['owner']:<15} {info['group']:<15} {str(size):>10}  {os.path.basename(path)}")
        if info["error"]:
            print(f"       -> {info['error']}")

    # Riepilogo per proprietario, utile per capire il pattern
    owners = {}
    for _, _, info in problems:
        owners[info["owner"]] = owners.get(info["owner"], 0) + 1
    print()
    log.info("Riepilogo per proprietario dei file non leggibili:")
    for owner, count in sorted(owners.items(), key=lambda x: -x[1]):
        print(f"    {owner}: {count} file")

    print()
    log.info(
        "Suggerimenti: chiedi al proprietario/amministratore i permessi di lettura "
        "(es. 'chmod g+r' o aggiunta al gruppo), oppure esegui il batch con un utente "
        "che abbia accesso (es. sudo -u <owner> ...)."
    )


# ============================================================
# CONTROLLO CARICO MACCHINA
# ============================================================

def wait_for_load(max_load: float, check_interval: int, throttle: bool) -> None:
    """Attende finche' il loadavg a 1 minuto non scende sotto max_load."""
    if not throttle:
        return
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return  # non disponibile (es. Windows), salta il controllo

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
        log.info(f"Carico rientrato (loadavg={load1:.2f}), riprendo l'elaborazione (atteso {waited}s)")


# ============================================================
# ESECUZIONE A BASSA PRIORITA'
# ============================================================

def build_run_prefix(nice_level: int, ionice_class: int, throttle: bool) -> list:
    """Costruisce il prefisso di comando (lista argv) per bassa priorita' CPU/IO."""
    if not throttle:
        return []
    prefix = []
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", str(ionice_class)]
    if shutil.which("nice"):
        prefix += ["nice", "-n", str(nice_level)]
    return prefix


def lower_own_priority(nice_level: int) -> None:
    """Abbassa la priorita' del processo Python stesso."""
    try:
        os.nice(nice_level)
    except (OSError, AttributeError):
        pass  # non disponibile su alcune piattaforme


# ============================================================
# ARGOMENTI
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Elabora in batch i file .nc elencati in air_names.csv, "
                     "con controllo carico e priorita' bassa.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("csv_file", help="File CSV con indice,path (es. air_names.csv)")
    parser.add_argument("--start", type=int, default=1, help="Riga di partenza (default: 1)")
    parser.add_argument("--end", type=int, default=None, help="Riga finale (default: tutte)")
    parser.add_argument("--variable", default="T_2M", help="Variabile CDO da estrarre (default: T_2M)")
    parser.add_argument("--output-base", default="extracted_points", help="Directory di output")
    parser.add_argument("--tmp-dir", default=None, help="Directory temporanea (default: automatica)")
    parser.add_argument("--keep-tmp", action="store_true", help="Non cancellare i file temporanei")
    parser.add_argument("--dry-run", action="store_true", help="Mostra senza eseguire nulla")
    parser.add_argument("--preflight", action="store_true",
                         help="Controlla solo la leggibilita' di tutti i file (permessi/proprietario), "
                              "senza copiare ne' estrarre nulla, poi esce")

    parser.add_argument("--max-load", type=float, default=None,
                         help="Soglia loadavg oltre la quale si attende (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30,
                         help="Secondi tra un controllo del carico e il successivo (default: 30)")
    parser.add_argument("--nice-level", type=int, default=15,
                         help="Livello nice, 0-19, piu' alto = priorita' piu' bassa (default: 15)")
    parser.add_argument("--ionice-class", type=int, default=3,
                         help="Classe ionice: 1=realtime 2=best-effort 3=idle (default: 3)")
    parser.add_argument("--no-throttle", action="store_true",
                         help="Disattiva controllo carico e nice/ionice")
    parser.add_argument("--extract-script", default="./extract_all.sh",
                         help="Percorso di extract_all.sh (default: ./extract_all.sh)")

    return parser.parse_args()


# ============================================================
# MAIN
# ============================================================

def main():
    args = parse_args()

    csv_path = Path(args.csv_file)
    if not csv_path.is_file():
        log.error(f"File CSV non trovato: {csv_path}")
        sys.exit(1)

    extract_script = Path(args.extract_script).resolve()
    if not extract_script.is_file():
        log.error(f"extract_all.sh non trovato: {extract_script}")
        sys.exit(1)

    throttle = not args.no_throttle
    max_load = args.max_load if args.max_load is not None else (os.cpu_count() or 4)

    if throttle:
        lower_own_priority(args.nice_level)
    run_prefix = build_run_prefix(args.nice_level, args.ionice_class, throttle)

    # Directory temporanea
    if args.tmp_dir:
        tmp_dir = Path(args.tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir_is_ours = False
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="air_names_tmp."))
        tmp_dir_is_ours = True
    log.info(f"Directory temporanea: {tmp_dir}")

    output_base = Path(args.output_base)
    output_base.mkdir(parents=True, exist_ok=True)

    # Legge il CSV (formato: "","x" header poi "idx","path")
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        rows = list(reader)[1:]  # salta header

    total_lines = len(rows)
    if total_lines == 0:
        log.error(f"File CSV vuoto (nessuna riga dati): {csv_path}")
        sys.exit(1)

    end_line = args.end if args.end is not None else total_lines

    if args.preflight:
        print_header("PREFLIGHT: CONTROLLO PERMESSI FILE")
        log.info(f"CSV sorgente: {csv_path}")
        log.info(f"Righe da controllare: {args.start}-{end_line} (su {total_lines} totali)")
        print()
        run_preflight(rows, args.start, end_line, total_lines)
        if not args.keep_tmp and tmp_dir_is_ours:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return

    print_header("ELABORAZIONE BATCH FILE COSMO-CLM")
    log.info(f"CSV sorgente: {csv_path}")
    log.info(f"Totale file: {total_lines}")
    log.info(f"Righe da elaborare: {args.start}-{end_line}")
    log.info(f"Variabile: {args.variable}")
    log.info(f"Output base: {output_base}")
    if throttle:
        log.info(
            f"Throttling attivo: max-load={max_load}, nice={args.nice_level}, "
            f"ionice-classe={args.ionice_class}, check-interval={args.check_interval}s"
        )
    else:
        log.warning("Throttling disattivato (--no-throttle): nessun limite di carico/priorita'")
    if args.dry_run:
        log.warning("Modalita DRY-RUN: nessuna copia/estrazione reale")
    print()

    success = fail = skipped = 0
    summary_path = output_base / "riepilogo_batch.csv"
    summary_rows = [["riga", "scenario", "anno_mese", "file_sorgente", "suffisso", "stato"]]

    try:
        for current, row in enumerate(rows, start=1):
            if current < args.start or current > end_line:
                continue

            if len(row) < 2 or not row[1].strip():
                log.warning(f"[{current}/{total_lines}] Riga vuota, salto")
                skipped += 1
                continue

            path = row[1].strip()
            filename = os.path.basename(path)
            scenario, yearmonth = parse_scenario_and_date(path)

            if not scenario or not yearmonth:
                log.error(f"[{current}/{total_lines}] Impossibile determinare scenario/data da: {filename}")
                summary_rows.append([current, "", "", path, "", "ERRORE_PARSING"])
                fail += 1
                continue

            prefix = SCENARIO_PREFIX.get(scenario, scenario)
            var_lc = args.variable.lower().replace("_", "")
            suffix = f"{prefix}_{var_lc}_{yearmonth}"

            scenario_outdir = output_base / scenario
            tmp_file = tmp_dir / filename

            print(f"[{current}/{total_lines}] {scenario} {yearmonth} ({filename})... ", end="")

            extract_cmd = run_prefix + [
                str(extract_script), str(tmp_file), suffix,
                "--variable", args.variable,
                "--output-dir", str(scenario_outdir),
            ]

            if args.dry_run:
                print("DRY-RUN")
                print(f'  cp "{path}" "{tmp_file}"')
                print(f"  {' '.join(extract_cmd)}")
                summary_rows.append([current, scenario, yearmonth, path, suffix, "DRY_RUN"])
                continue

            # Attende se il carico e' troppo alto
            wait_for_load(max_load, args.check_interval, throttle)

            # Copia il file sorgente in locale/temporaneo
            try:
                shutil.copy2(path, tmp_file)
            except PermissionError as e:
                print("FALLITO (permesso negato)")
                info = describe_access(path)
                log.error(
                    f"Permesso negato per: {path}\n"
                    f"    permessi={info['mode']} proprietario={info['owner']} gruppo={info['group']} "
                    f"(utente corrente: {getpass.getuser()})"
                )
                summary_rows.append([current, scenario, yearmonth, path, suffix, "ERRORE_PERMESSI"])
                fail += 1
                continue
            except (OSError, shutil.Error) as e:
                print("FALLITO (copia)")
                log.error(f"Copia fallita per: {path} ({e})")
                summary_rows.append([current, scenario, yearmonth, path, suffix, "ERRORE_COPIA"])
                fail += 1
                continue

            scenario_outdir.mkdir(parents=True, exist_ok=True)

            log_file = tmp_dir / f"{suffix}.log"
            with open(log_file, "w") as lf:
                result = subprocess.run(extract_cmd, stdout=lf, stderr=subprocess.STDOUT)

            if result.returncode == 0:
                print("OK")
                success += 1
                summary_rows.append([current, scenario, yearmonth, path, suffix, "OK"])
            else:
                print("FALLITO (estrazione)")
                log.error(f"Estrazione fallita per: {filename} (vedi {log_file})")
                summary_rows.append([current, scenario, yearmonth, path, suffix, "ERRORE_ESTRAZIONE"])
                fail += 1

            if not args.keep_tmp:
                tmp_file.unlink(missing_ok=True)

    finally:
        with open(summary_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(summary_rows)

        if not args.keep_tmp and tmp_dir_is_ours:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    print()
    print("=" * 60)
    print("RIEPILOGO BATCH:")
    print(f"  Successi: {success}")
    print(f"  Falliti:  {fail}")
    print(f"  Saltati:  {skipped}")
    print(f"  Riepilogo salvato in: {summary_path}")
    print("=" * 60)
    log.info("Elaborazione batch completata!")


if __name__ == "__main__":
    main()
