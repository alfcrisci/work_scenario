#!/bin/bash
# avvia_batch.sh - Lancia process_air_names.sh in background, a bassa priorita',
# in modo che continui a girare anche chiudendo il terminale/SSH.
#
# Utilizzo:
#   ./avvia_batch.sh air_names.csv [opzioni passate a process_air_names.sh]
#
# ESEMPI:
#   ./avvia_batch.sh air_names.csv
#   ./avvia_batch.sh air_names.csv --max-load 4 --nice-level 19 --variable T_2M
#
# Al termine dell'avvio stampa PID e file di log; il processo sopravvive
# alla chiusura della shell (nohup + setsid, output disaccoppiato dal terminale).
#
# Per controllare lo stato:
#   tail -f logs/batch_<timestamp>.log
#   ps -o pid,ppid,ni,cmd -p <PID>
#
# Per fermarlo:
#   kill <PID>

set -uo pipefail

if [ $# -lt 1 ]; then
    echo "Utilizzo: $0 air_names.csv [opzioni per process_air_names.sh]"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNNER="$SCRIPT_DIR/process_air_names.sh"

if [ ! -f "$RUNNER" ]; then
    echo "Errore: process_air_names.sh non trovato in $SCRIPT_DIR"
    exit 1
fi
chmod +x "$RUNNER"

mkdir -p "$SCRIPT_DIR/logs"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
LOG_FILE="$SCRIPT_DIR/logs/batch_${TIMESTAMP}.log"
PID_FILE="$SCRIPT_DIR/logs/batch_${TIMESTAMP}.pid"

echo "Avvio batch in background..."
echo "  Comando: $RUNNER $*"
echo "  Log:     $LOG_FILE"

# setsid: stacca completamente il processo dal terminale (nuova sessione),
# cosi' non riceve SIGHUP alla chiusura della shell.
# nohup: ulteriore garanzia di ignorare SIGHUP.
# nice: priorita' CPU bassa fin dal lancio (process_air_names.sh si abbassa
# comunque da solo con renice, ma partiamo gia' bassi).
setsid nohup nice -n 15 "$RUNNER" "$@" > "$LOG_FILE" 2>&1 < /dev/null &

BATCH_PID=$!
echo "$BATCH_PID" > "$PID_FILE"
disown

sleep 1

if kill -0 "$BATCH_PID" 2>/dev/null; then
    echo ""
    echo "Batch avviato correttamente."
    echo "  PID:      $BATCH_PID  (salvato in $PID_FILE)"
    echo "  Log live: tail -f $LOG_FILE"
    echo "  Stato:    ps -o pid,ppid,ni,pcpu,pmem,etime,cmd -p $BATCH_PID"
    echo "  Stop:     kill $BATCH_PID"
else
    echo ""
    echo "Attenzione: il processo non risulta attivo, controlla $LOG_FILE"
    exit 1
fi
