#!/usr/bin/env python3
"""
avvia_batch.py - Lancia in background, a bassa priorita', l'intera pipeline:

  1) process_air_names.py   -> estrae i punti stazione dai file COSMO-CLM
  2) genera_serie_excel.py  -> concatena le estrazioni mensili (anche su
                                anni/decadi diversi) in serie orarie
                                poliennali ed esporta un .xlsx per stazione
                                con i fogli storico/rcp45/rcp85

Il processo e' completamente staccato dal terminale (equivalente di
'nohup ... &' + 'setsid'): continua a girare anche chiudendo la shell/SSH.

Utilizzo:
  ./avvia_batch.py air_names.csv [opzioni]

Esempi:
  # pipeline completa, priorita' bassa, con soglia di carico personalizzata
  ./avvia_batch.py air_names.csv --max-load 4 --nice-level 19

  # solo estrazione, salta la generazione Excel
  ./avvia_batch.py air_names.csv --skip-excel

  # rigenera solo gli Excel da estrazioni gia' fatte in precedenza
  ./avvia_batch.py air_names.csv --only-excel

  # elabora solo alcune stazioni nello stadio Excel
  ./avvia_batch.py air_names.csv --station Firenze --station Pisa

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
        description="Lancia in background la pipeline estrazione + Excel.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("csv_file", help="File CSV con indice,path (es. air_names.csv)")

    # --- condivise tra le due fasi ---
    parser.add_argument("--output-base", default="extracted_points",
                         help="Directory delle estrazioni (default: extracted_points)")
    parser.add_argument("--variable", default="T_2M", help="Variabile dati (default: T_2M)")
    parser.add_argument("--max-load", type=float, default=None,
                         help="Soglia loadavg oltre la quale si attende (default: numero di core)")
    parser.add_argument("--check-interval", type=int, default=30,
                         help="Secondi tra un controllo del carico e il successivo (default: 30)")
    parser.add_argument("--nice-level", type=int, default=15,
                         help="Livello nice, 0-19 (default: 15)")
    parser.add_argument("--ionice-class", type=int, default=3,
                         help="Classe ionice: 1=realtime 2=best-effort 3=idle (default: 3)")
    parser.add_argument("--no-throttle", action="store_true",
                         help="Disattiva controllo carico e nice/ionice in entrambe le fasi")

    # --- solo estrazione (process_air_names.py) ---
    parser.add_argument("--start", type=int, default=None, help="[estrazione] riga di partenza nel CSV")
    parser.add_argument("--end", type=int, default=None, help="[estrazione] riga finale nel CSV")
    parser.add_argument("--keep-tmp", action="store_true", help="[estrazione] non cancella i file temporanei")
    parser.add_argument("--dry-run", action="store_true", help="[estrazione] simula senza copiare/estrarre")
    parser.add_argument("--preflight", action="store_true",
                         help="[estrazione] controlla solo i permessi dei file ed esce (salta anche l'Excel)")
    parser.add_argument("--extract-script", default="./extract_all.sh",
                         help="[estrazione] percorso di extract_all.sh (default: ./extract_all.sh)")
    parser.add_argument("--tmp-dir", default=None, help="[estrazione] directory temporanea")

    # --- solo generazione Excel (genera_serie_excel.py) ---
    parser.add_argument("--excel-output-dir", default="excel_stazioni",
                         help="[excel] directory di output degli .xlsx (default: excel_stazioni)")
    parser.add_argument("--station", action="append", default=None,
                         help="[excel] elabora solo la stazione indicata (ripetibile)")
    parser.add_argument("--overwrite", action="store_true",
                         help="[excel] sovrascrive gli .xlsx gia' esistenti")
    parser.add_argument("--no-fascia-oraria", action="store_true",
                         help="[excel] non aggiungere la colonna categorica 'fascia_oraria'")
    parser.add_argument("--fascia-edges", default=None,
                         help="[excel] estremi orari delle fasce, es. '0,6,12,18,24'")
    parser.add_argument("--fascia-labels", default=None,
                         help="[excel] etichette delle fasce, es. 'Notte,Mattina,Pomeriggio,Sera'")
    parser.add_argument("--no-turni-stagionali", action="store_true",
                         help="[excel] non aggiungere le colonne booleane per i turni stagionali")
    parser.add_argument("--turni-estate", default=None,
                         help="[excel] turni estivi, es. '3-11,4-12,5-13,6-14,7-15,8-16'")
    parser.add_argument("--turni-inverno", default=None,
                         help="[excel] turni invernali, es. '4-12,5-13,6-14,7-15,8-16,9-17'")
    parser.add_argument("--mesi-estate", default=None,
                         help="[excel] intervallo mesi estate, es. '4-10'")
    parser.add_argument("--no-wtl", action="store_true",
                         help="[excel] non aggiungere le colonne UP_airTI_WTL/mean_airTI_WTL/LP_airTI_WTL")

    # --- controllo pipeline ---
    parser.add_argument("--skip-excel", action="store_true",
                         help="Esegue solo l'estrazione, salta la generazione degli Excel")
    parser.add_argument("--only-excel", action="store_true",
                         help="Salta l'estrazione, esegue solo la generazione degli Excel "
                              "(utile per rigenerare gli xlsx da estrazioni gia' fatte)")

    return parser.parse_args()


def build_extract_cmd(python_exe, script_dir, args) -> list:
    cmd = [python_exe, str(script_dir / "process_air_names.py"), args.csv_file]
    cmd += ["--output-base", args.output_base, "--variable", args.variable]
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
    cmd = [python_exe, str(script_dir / "genera_serie_excel.py")]
    cmd += ["--extracted-dir", args.output_base, "--output-dir", args.excel_output_dir]
    cmd += ["--variable", args.variable]
    cmd += ["--nice-level", str(args.nice_level)]
    cmd += ["--check-interval", str(args.check_interval)]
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
        required.append(script_dir / "process_air_names.py")
    if not args.skip_excel and not args.preflight:
        required.append(script_dir / "genera_serie_excel.py")
    missing = [p for p in required if not p.is_file()]
    if missing:
        print("Errore: file mancanti nella directory dello script:")
        for p in missing:
            print(f"  - {p}")
        sys.exit(1)

    # Costruisce la catena di comandi (bash -c "cmd1 && cmd2") cosi' l'intera
    # pipeline gira come un unico processo in background, in sequenza.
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
        # start_new_session=True crea gia' una nuova sessione (equivalente a
        # setsid); qui ignoriamo anche SIGHUP (equivalente a nohup) cosi' la
        # pipeline sopravvive alla chiusura del terminale/SSH.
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
