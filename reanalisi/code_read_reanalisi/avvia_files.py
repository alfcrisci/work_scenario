#!/usr/bin/env python3
"""
avvia_files.py - Lancia in background, a bassa priorita', la pipeline "semplice":

  1) process_files.py           -> estrae i punti stazione in una directory
                                    piatta, con nome file basato su pattern
  2) genera_excel_directory.py  -> legge quella directory e produce un .xlsx
                                    a foglio singolo per stazione

Il processo e' completamente staccato dal terminale (nohup + setsid):
continua a girare anche chiudendo la shell/SSH.

Utilizzo:
  ./avvia_files.py air_names.csv [opzioni]

Esempi:
  # pipeline completa con i default (output mensile <anno_mese>)
  ./avvia_files.py air_names.csv

  # file sorgente gia' annuali, output <provincia>_<anno>.nc
  ./avvia_files.py air_names.csv \\
      --input-pattern "*_<anno>.nc" --output-pattern "<anno>" \\
      --excel-pattern "<provincia>_<anno>.nc"

  # solo estrazione, o solo rigenerazione Excel da dati gia' estratti
  ./avvia_files.py air_names.csv --skip-excel
  ./avvia_files.py air_names.csv --only-excel --overwrite

Per controllare lo stato:
  tail -f logs/batch_<timestamp>.log
  ps -o pid,ppid,ni,pcpu,pmem,etime,cmd -p <PID>

Per fermarlo:
  kill <PID>
"""

import argparse
import datetime
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path


def parse_args():
    parser = argparse.ArgumentParser(
        description="Lancia in background la pipeline 'semplice' (process_files.py + genera_excel_directory.py).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("csv_file", help="CSV con indice,path dei file sorgente")

    # --- condivise ---
    parser.add_argument("--output-dir", default="dati_nc",
                         help="Directory piatta delle estrazioni, usata anche come input per l'Excel (default: dati_nc)")
    parser.add_argument("--variable", default="T_2M", help="Variabile dati (default: T_2M)")
    parser.add_argument("--max-load", type=float, default=None,
                         help="Soglia loadavg oltre la quale si attende (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30,
                         help="Secondi tra un controllo del carico e il successivo (default: 30)")
    parser.add_argument("--nice-level", type=int, default=15,
                         help="Livello nice, 0-19 (default: 15)")
    parser.add_argument("--ionice-class", type=int, default=3,
                         help="Classe ionice (default: 3)")
    parser.add_argument("--no-throttle", action="store_true",
                         help="Disattiva controllo carico e nice/ionice in entrambe le fasi")

    # --- solo estrazione (process_files.py) ---
    parser.add_argument("--input-pattern", default="*_<anno_mese>.nc",
                         help="[estrazione] pattern nome file sorgente (default: '*_<anno_mese>.nc')")
    parser.add_argument("--output-pattern", default="<anno_mese>",
                         help="[estrazione] pattern suffisso file di output (default: '<anno_mese>')")
    parser.add_argument("--start", type=int, default=None, help="[estrazione] riga di partenza nel CSV")
    parser.add_argument("--end", type=int, default=None, help="[estrazione] riga finale nel CSV")
    parser.add_argument("--keep-tmp", action="store_true", help="[estrazione] non cancella i file temporanei")
    parser.add_argument("--dry-run", action="store_true", help="[estrazione] simula senza copiare/estrarre")
    parser.add_argument("--preflight", action="store_true",
                         help="[estrazione] controlla solo i permessi ed esce (salta anche l'Excel)")
    parser.add_argument("--extract-script", default="./extract_all.sh",
                         help="[estrazione] percorso di extract_all.sh (default: ./extract_all.sh)")
    parser.add_argument("--tmp-dir", default=None, help="[estrazione] directory temporanea")

    # --- solo generazione Excel (genera_excel_directory.py) ---
    parser.add_argument("--excel-pattern", default=None,
                         help="[excel] pattern nome file per genera_excel_directory.py "
                              "(default: uguale a --output-pattern, con <provincia>_ davanti)")
    parser.add_argument("--excel-output-dir", default="excel_output",
                         help="[excel] directory di output degli .xlsx (default: excel_output)")
    parser.add_argument("--sheet-name", default="dati", help="[excel] nome dell'unico foglio (default: dati)")
    parser.add_argument("--station", action="append", default=None,
                         help="[excel] elabora solo la stazione indicata (ripetibile)")
    parser.add_argument("--overwrite", action="store_true", help="[excel] sovrascrive gli .xlsx gia' esistenti")
    parser.add_argument("--no-fascia-oraria", action="store_true", help="[excel] disattiva colonna fascia_oraria")
    parser.add_argument("--fascia-edges", default=None, help="[excel] estremi fasce orarie")
    parser.add_argument("--fascia-labels", default=None, help="[excel] etichette fasce orarie")
    parser.add_argument("--no-turni-stagionali", action="store_true", help="[excel] disattiva turni stagionali")
    parser.add_argument("--turni-estate", default=None, help="[excel] turni estivi")
    parser.add_argument("--turni-inverno", default=None, help="[excel] turni invernali")
    parser.add_argument("--mesi-estate", default=None, help="[excel] intervallo mesi estate")
    parser.add_argument("--no-wtl", action="store_true",
                         help="[excel] non aggiungere le colonne UP_airTI_WTL/mean_airTI_WTL/LP_airTI_WTL")

    # --- controllo pipeline ---
    parser.add_argument("--skip-excel", action="store_true", help="Esegue solo l'estrazione")
    parser.add_argument("--only-excel", action="store_true", help="Esegue solo la generazione Excel")

    return parser.parse_args()


def build_extract_cmd(python_exe, script_dir, args) -> list:
    cmd = [python_exe, str(script_dir / "process_files.py"), args.csv_file]
    cmd += ["--output-dir", args.output_dir, "--variable", args.variable]
    cmd += ["--input-pattern", args.input_pattern, "--output-pattern", args.output_pattern]
    cmd += ["--nice-level", str(args.nice_level), "--ionice-class", str(args.ionice_class)]
    cmd += ["--check-interval", str(args.check_interval)]
    if args.max_load is not None:
        cmd += ["--max-load", str(args.max_load)]
    if args.no_throttle:
        cmd += ["--no-throttle"]
    if args.start is not None:
        cmd += ["--start", str(args.start)]
    if args.end is not None:
        cmd += ["--end", str(args.end)]
    if args.keep_tmp:
        cmd += ["--keep-tmp"]
    if args.dry_run:
        cmd += ["--dry-run"]
    if args.preflight:
        cmd += ["--preflight"]
    if args.tmp_dir:
        cmd += ["--tmp-dir", args.tmp_dir]
    cmd += ["--extract-script", args.extract_script]
    return cmd


def build_excel_cmd(python_exe, script_dir, args) -> list:
    # Se non specificato, deduce il pattern Excel da --output-pattern:
    # process_files.py produce "<Stazione>_<suffisso>.nc" -> "<provincia>_<output-pattern>.nc"
    excel_pattern = args.excel_pattern or f"<provincia>_{args.output_pattern}.nc"

    cmd = [python_exe, str(script_dir / "genera_excel_directory.py"), args.output_dir]
    cmd += ["--pattern", excel_pattern, "--output-dir", args.excel_output_dir]
    cmd += ["--sheet-name", args.sheet_name, "--variable", args.variable]
    cmd += ["--nice-level", str(args.nice_level), "--check-interval", str(args.check_interval)]
    if args.max_load is not None:
        cmd += ["--max-load", str(args.max_load)]
    if args.no_throttle:
        cmd += ["--no-throttle"]
    if args.station:
        for s in args.station:
            cmd += ["--station", s]
    if args.overwrite:
        cmd += ["--overwrite"]
    if args.no_fascia_oraria:
        cmd += ["--no-fascia-oraria"]
    if args.fascia_edges:
        cmd += ["--fascia-edges", args.fascia_edges]
    if args.fascia_labels:
        cmd += ["--fascia-labels", args.fascia_labels]
    if args.no_turni_stagionali:
        cmd += ["--no-turni-stagionali"]
    if args.turni_estate:
        cmd += ["--turni-estate", args.turni_estate]
    if args.turni_inverno:
        cmd += ["--turni-inverno", args.turni_inverno]
    if args.mesi_estate:
        cmd += ["--mesi-estate", args.mesi_estate]
    if args.no_wtl:
        cmd += ["--no-wtl"]
    return cmd


def main():
    args = parse_args()

    if args.skip_excel and args.only_excel:
        print("Errore: --skip-excel e --only-excel sono mutuamente esclusivi.")
        sys.exit(1)

    script_dir = Path(__file__).resolve().parent
    python_exe = sys.executable

    required = []
    if not args.only_excel:
        required.append(script_dir / "process_files.py")
    if not args.skip_excel and not args.preflight:
        required.append(script_dir / "genera_excel_directory.py")
    missing = [p for p in required if not p.is_file()]
    if missing:
        print("Errore: file mancanti nella directory dello script:")
        for p in missing:
            print(f"  - {p}")
        sys.exit(1)

    stages = []
    if not args.only_excel:
        stages.append(build_extract_cmd(python_exe, script_dir, args))
    if not args.skip_excel and not args.preflight:
        stages.append(build_excel_cmd(python_exe, script_dir, args))

    if not stages:
        print("Nulla da eseguire (controlla --skip-excel/--only-excel/--preflight).")
        sys.exit(1)

    chained = " && ".join(shlex.join(cmd) for cmd in stages)

    logs_dir = script_dir / "logs"
    logs_dir.mkdir(exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = logs_dir / f"batch_{timestamp}.log"
    pid_file = logs_dir / f"batch_{timestamp}.pid"

    print("Avvio pipeline in background...")
    for i, cmd in enumerate(stages, start=1):
        print(f"  Stadio {i}: {shlex.join(cmd)}")
    print(f"  Log: {log_file}")

    def ignore_sighup():
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    with open(log_file, "w") as lf:
        proc = subprocess.Popen(
            ["bash", "-c", chained],
            stdout=lf,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            preexec_fn=ignore_sighup,
            start_new_session=True,
            cwd=script_dir,
        )

    pid_file.write_text(str(proc.pid))
    time.sleep(1)

    if proc.poll() is None:
        print()
        print("Pipeline avviata correttamente.")
        print(f"  PID:      {proc.pid}  (salvato in {pid_file})")
        print(f"  Log live: tail -f {log_file}")
        print(f"  Stato:    ps -o pid,ppid,ni,pcpu,pmem,etime,cmd -p {proc.pid}")
        print(f"  Stop:     kill {proc.pid}")
    elif proc.returncode == 0:
        print()
        print("Pipeline completata (era abbastanza breve da finire subito).")
        print(f"  Log: {log_file}")
    else:
        print()
        print(f"Attenzione: il processo e' terminato con errore (returncode={proc.returncode}), "
              f"controlla {log_file}")
        sys.exit(1)


if __name__ == "__main__":
    main()
