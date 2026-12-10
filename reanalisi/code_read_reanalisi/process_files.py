#!/usr/bin/env python3
"""
process_files.py - Estrae i punti stazione da una lista di file sorgente
elencati in un CSV (stesso ruolo di air_names.csv), usando extract_all.sh,
e scrive l'output in UNA SOLA directory piatta (senza sottocartelle per
scenario), con un nome file costruito da un pattern personalizzabile
pensato per essere poi letto da genera_excel_directory.py.

Formato CSV atteso (identico a air_names.csv):
  "","x"
  "1","/percorso/al/file_sorgente_198101.nc"
  "2","/percorso/al/file_sorgente_198102.nc"
  ...

Per ogni riga:
  1) il nome del file sorgente viene interpretato con --input-pattern per
     ricavare anno/mese/variabile
  2) questi valori vengono usati per costruire il "suffisso" secondo
     --output-pattern, passato a extract_all.sh
  3) extract_all.sh produce, per ogni stazione, un file
     "<Stazione>_<suffisso>.nc" nella directory di output (piatta)

Segnaposto supportati in --input-pattern e --output-pattern:
  <anno>        anno a 4 cifre
  <mese>        mese a 2 cifre
  <anno_mese>   anno+mese a 6 cifre insieme
  <variabile>   codice variabile
  *             parte variabile ignorata (solo in --input-pattern)

Se --input-pattern cattura <anno_mese>, <anno> e <mese> vengono derivati
automaticamente (e viceversa), quindi puoi usare in --output-pattern un
segnaposto diverso da quello catturato in ingresso.

Utilizzo:
  ./process_files.py air_names.csv [opzioni]

Esempi:
  # input mensile (es. COSMO-CLM), output mensile (default, nessuna collisione)
  ./process_files.py air_names.csv --output-dir dati_nc

  # input gia' annuale, output annuale semplice <provincia>_<anno>.nc
  ./process_files.py air_names.csv \\
      --input-pattern "*_<anno>.nc" --output-pattern "<anno>"

  # controllo permessi prima di un lancio lungo
  ./process_files.py air_names.csv --preflight
"""

import argparse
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
    COLORS = {"INFO": "\033[1;34m", "WARNING": "\033[1;33m", "ERROR": "\033[1;31m"}
    RESET = "\033[0m"

    def format(self, record):
        color = self.COLORS.get(record.levelname, "")
        label = {"INFO": "INFO", "WARNING": "ATTENZIONE", "ERROR": "ERRORE"}.get(
            record.levelname, record.levelname
        )
        prefix = f"{color}[{label}]{self.RESET}" if color else f"[{label}]"
        return f"{prefix} {record.getMessage()}"


log = logging.getLogger("process_files")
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
# PATTERN NOME FILE SORGENTE -> GRUPPI (anno/mese/anno_mese/variabile)
# ============================================================

PLACEHOLDER_REGEX = {
    "anno": r"(?P<anno>\d{4})",
    "mese": r"(?P<mese>\d{2})",
    "anno_mese": r"(?P<anno_mese>\d{6})",
    "variabile": r"(?P<variabile>[A-Za-z0-9]+)",
}


def compile_input_pattern(pattern: str):
    """Converte '--input-pattern' in una regex con gruppi nominati.
    A differenza di genera_excel_directory.py non richiede <provincia>
    (i file sorgente non sono per-stazione)."""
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

    if not ({"anno", "anno_mese"} & set(group_names)):
        raise ValueError("--input-pattern deve contenere <anno> o <anno_mese>")

    return re.compile(".*" + "".join(regex_pieces) + "$"), group_names


def normalize_groups(groups: dict) -> dict:
    """Deriva anno/mese <-> anno_mese quando possibile, cosi' --output-pattern
    puo' usare un segnaposto diverso da quello catturato in --input-pattern."""
    g = dict(groups)
    if "anno_mese" in g and g["anno_mese"]:
        g.setdefault("anno", g["anno_mese"][:4])
        g.setdefault("mese", g["anno_mese"][4:6])
    elif "anno" in g and "mese" in g and g["anno"] and g["mese"]:
        g.setdefault("anno_mese", f"{g['anno']}{g['mese']}")
    return g


def build_output_suffix(output_pattern: str, groups: dict) -> str:
    """Sostituisce i segnaposto in --output-pattern con i valori disponibili."""
    def repl(m):
        name = m.group(1)
        if name not in groups or not groups[name]:
            raise ValueError(
                f"--output-pattern usa <{name}> ma non e' disponibile "
                f"(catturato da --input-pattern: {list(groups.keys())})"
            )
        return groups[name]

    result, n = re.subn(r"<(\w+)>", repl, output_pattern)
    return result


# ============================================================
# DIAGNOSTICA PERMESSI (preflight)
# ============================================================

def describe_access(path: str) -> dict:
    info = {"exists": False, "readable": False, "owner": "?", "group": "?", "mode": "?", "size": None, "error": None}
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
        info["error"] = f"permesso negato anche su stat(): {e}"
    except OSError as e:
        info["error"] = str(e)
    return info


def run_preflight(rows, start, end):
    current_user = getpass.getuser()
    log.info(f"Preflight: utente corrente = {current_user}")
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

    owners = {}
    for _, _, info in problems:
        owners[info["owner"]] = owners.get(info["owner"], 0) + 1
    print()
    log.info("Riepilogo per proprietario dei file non leggibili:")
    for owner, count in sorted(owners.items(), key=lambda x: -x[1]):
        print(f"    {owner}: {count} file")


# ============================================================
# CARICO MACCHINA E PRIORITA'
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


def build_run_prefix(nice_level: int, ionice_class: int, throttle: bool) -> list:
    if not throttle:
        return []
    prefix = []
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", str(ionice_class)]
    if shutil.which("nice"):
        prefix += ["nice", "-n", str(nice_level)]
    return prefix


# ============================================================
# ARGOMENTI
# ============================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description="Estrae le stazioni da un CSV di file sorgente in una directory piatta, "
                     "con nome file basato su pattern (per genera_excel_directory.py).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("csv_file", help="CSV con indice,path dei file sorgente (stesso formato di air_names.csv)")
    parser.add_argument("--input-pattern", default="*_<anno_mese>.nc",
                         help="Pattern per interpretare il nome dei file sorgente (default: '*_<anno_mese>.nc')")
    parser.add_argument("--output-pattern", default="<anno_mese>",
                         help="Pattern per il suffisso del nome file di output (default: '<anno_mese>'). "
                              "ATTENZIONE: se usi solo <anno> con sorgenti mensili, i mesi si "
                              "sovrascrivono a vicenda: usalo solo se i file sorgente sono gia' annuali.")
    parser.add_argument("--output-dir", default="dati_nc",
                         help="Directory di output, piatta (default: dati_nc)")
    parser.add_argument("--variable", default="T_2M", help="Variabile CDO da estrarre (default: T_2M)")
    parser.add_argument("--extract-script", default="./extract_all.sh",
                         help="Percorso di extract_all.sh (default: ./extract_all.sh)")

    parser.add_argument("--start", type=int, default=1, help="Riga di partenza nel CSV (default: 1)")
    parser.add_argument("--end", type=int, default=None, help="Riga finale nel CSV (default: tutte)")
    parser.add_argument("--tmp-dir", default=None, help="Directory temporanea (default: automatica)")
    parser.add_argument("--keep-tmp", action="store_true", help="Non cancellare i file temporanei")
    parser.add_argument("--dry-run", action="store_true", help="Mostra senza eseguire nulla")
    parser.add_argument("--preflight", action="store_true",
                         help="Controlla solo la leggibilita' dei file sorgente ed esce")

    parser.add_argument("--max-load", type=float, default=None,
                         help="Soglia loadavg oltre la quale si attende (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30,
                         help="Secondi tra un controllo del carico e il successivo (default: 30)")
    parser.add_argument("--nice-level", type=int, default=15,
                         help="Livello nice, 0-19 (default: 15)")
    parser.add_argument("--ionice-class", type=int, default=3,
                         help="Classe ionice: 1=realtime 2=best-effort 3=idle (default: 3)")
    parser.add_argument("--no-throttle", action="store_true",
                         help="Disattiva controllo carico e nice/ionice")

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

    try:
        input_regex, input_groups = compile_input_pattern(args.input_pattern)
    except ValueError as e:
        log.error(f"--input-pattern non valido: {e}")
        sys.exit(1)

    # Verifica a vuoto che --output-pattern sia costruibile dai gruppi disponibili
    # (dopo normalizzazione anno<->anno_mese)
    dummy_groups = normalize_groups({g: ("0" * 6 if g == "anno_mese" else "0" * (4 if g == "anno" else 2 if g == "mese" else 1)) for g in input_groups})
    try:
        build_output_suffix(args.output_pattern, dummy_groups)
    except ValueError as e:
        log.error(f"--output-pattern non valido: {e}")
        sys.exit(1)

    throttle = not args.no_throttle
    max_load = args.max_load if args.max_load is not None else (os.cpu_count() or 4)
    if throttle:
        lower_own_priority(args.nice_level)
    run_prefix = build_run_prefix(args.nice_level, args.ionice_class, throttle)

    import csv as csv_module
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv_module.reader(f))[1:]

    total_lines = len(rows)
    if total_lines == 0:
        log.error(f"File CSV vuoto: {csv_path}")
        sys.exit(1)
    end_line = args.end if args.end is not None else total_lines

    if args.preflight:
        print_header("PREFLIGHT: CONTROLLO PERMESSI FILE SORGENTE")
        log.info(f"CSV sorgente: {csv_path}")
        log.info(f"Righe da controllare: {args.start}-{end_line} (su {total_lines} totali)")
        print()
        run_preflight(rows, args.start, end_line)
        return

    if args.tmp_dir:
        tmp_dir = Path(args.tmp_dir)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir_is_ours = False
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="process_files_tmp."))
        tmp_dir_is_ours = True
    log.info(f"Directory temporanea: {tmp_dir}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    print_header("ESTRAZIONE FILE (DIRECTORY PIATTA, PATTERN PERSONALIZZATO)")
    log.info(f"CSV sorgente: {csv_path}")
    log.info(f"Totale file: {total_lines}  |  Righe da elaborare: {args.start}-{end_line}")
    log.info(f"Input pattern: '{args.input_pattern}'  |  Output pattern (suffisso): '{args.output_pattern}'")
    log.info(f"Variabile: {args.variable}  |  Output dir: {output_dir}")
    if throttle:
        log.info(f"Throttling attivo: max-load={max_load}, nice={args.nice_level}, ionice-classe={args.ionice_class}")
    if args.dry_run:
        log.warning("Modalita DRY-RUN: nessuna copia/estrazione reale")
    print()

    seen_outputs = {}  # suffisso -> prima riga che lo ha prodotto (per rilevare collisioni)
    success = fail = skipped = 0
    summary_rows = [["riga", "file_sorgente", "suffisso", "stato"]]

    for current, row in enumerate(rows, start=1):
        if current < args.start or current > end_line:
            continue
        if len(row) < 2 or not row[1].strip():
            print(f"[{current}/{total_lines}] riga vuota, salto")
            skipped += 1
            continue

        path = row[1].strip()
        filename = os.path.basename(path)

        m = input_regex.match(filename)
        if not m:
            log.error(f"[{current}/{total_lines}] il nome file non corrisponde a --input-pattern: {filename}")
            summary_rows.append([current, path, "", "ERRORE_PATTERN"])
            fail += 1
            continue

        groups = normalize_groups(m.groupdict())
        try:
            suffix = build_output_suffix(args.output_pattern, groups)
        except ValueError as e:
            log.error(f"[{current}/{total_lines}] {e}")
            summary_rows.append([current, path, "", "ERRORE_OUTPUT_PATTERN"])
            fail += 1
            continue

        if suffix in seen_outputs:
            log.warning(
                f"[{current}/{total_lines}] suffisso '{suffix}' gia' usato dalla riga {seen_outputs[suffix]}: "
                f"i file di output di questa riga sovrascriveranno quelli precedenti!"
            )
        seen_outputs[suffix] = current

        tmp_file = tmp_dir / filename
        print(f"[{current}/{total_lines}] {filename} -> suffisso '{suffix}'... ", end="")

        if args.dry_run:
            print("DRY-RUN")
            print(f'  cp "{path}" "{tmp_file}"')
            print(f"  {' '.join(run_prefix)} {extract_script} \"{tmp_file}\" \"{suffix}\" --variable {args.variable} --output-dir \"{output_dir}\"")
            summary_rows.append([current, path, suffix, "DRY_RUN"])
            continue

        wait_for_load(max_load, args.check_interval, throttle)

        if not run_prefix:
            copy_ok = True
            try:
                shutil.copy2(path, tmp_file)
            except (OSError, shutil.Error) as e:
                copy_ok = False
                copy_err = str(e)
        else:
            r = subprocess.run(run_prefix + ["cp", path, str(tmp_file)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            copy_ok = r.returncode == 0
            copy_err = r.stderr

        if not copy_ok:
            print("FALLITO (copia)")
            log.error(f"Copia fallita per: {path} ({copy_err})")
            summary_rows.append([current, path, suffix, "ERRORE_COPIA"])
            fail += 1
            continue

        extract_cmd = run_prefix + [
            str(extract_script), str(tmp_file), suffix,
            "--variable", args.variable, "--output-dir", str(output_dir),
        ]
        log_file = tmp_dir / f"{suffix}_{current}.log"
        with open(log_file, "w") as lf:
            result = subprocess.run(extract_cmd, stdout=lf, stderr=subprocess.STDOUT)

        if result.returncode == 0:
            print("OK")
            success += 1
            summary_rows.append([current, path, suffix, "OK"])
        else:
            print("FALLITO (estrazione)")
            log.error(f"Estrazione fallita per: {filename} (vedi {log_file})")
            summary_rows.append([current, path, suffix, "ERRORE_ESTRAZIONE"])
            fail += 1

        if not args.keep_tmp:
            tmp_file.unlink(missing_ok=True)

    summary_path = output_dir / "riepilogo_process_files.csv"
    import csv as csv_module
    with open(summary_path, "w", newline="", encoding="utf-8") as f:
        csv_module.writer(f).writerows(summary_rows)

    if not args.keep_tmp and tmp_dir_is_ours:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print()
    print("=" * 60)
    print("RIEPILOGO:")
    print(f"  Successi: {success}")
    print(f"  Falliti:  {fail}")
    print(f"  Saltati:  {skipped}")
    print(f"  Riepilogo salvato in: {summary_path}")
    print("=" * 60)
    log.info("Elaborazione completata!")


if __name__ == "__main__":
    main()
