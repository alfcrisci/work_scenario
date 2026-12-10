#!/bin/bash
# process_air_names.sh - Elabora in batch tutti i file .nc elencati in air_names.csv
# Per ogni riga: copia il file remoto/sorgente in una directory temporanea,
# ricava anno/mese e scenario (historical/rcp45/rcp85) dal nome file,
# e lancia extract_all.sh con il suffisso corretto (es. H_t2m_200008).
#
# Utilizzo:
#   ./process_air_names.sh air_names.csv [opzioni]
#
# OPZIONI:
#   --start N          Riga di partenza nel CSV (default: 1, dopo l'header)
#   --end N            Riga finale nel CSV (default: tutte)
#   --variable VAR     Variabile CDO da estrarre (default: T_2M)
#   --output-base DIR  Directory base di output (default: extracted_points)
#   --tmp-dir DIR      Directory temporanea per la copia dei file (default: mktemp -d)
#   --keep-tmp         Non cancellare i file temporanei dopo l'elaborazione
#   --dry-run          Mostra cosa farebbe senza copiare/eseguire nulla
#
#   --max-load N       Carico (loadavg 1 min) oltre il quale lo script si mette
#                       in pausa prima di lanciare il file successivo
#                       (default: numero di core della macchina, es. 8)
#   --check-interval N Secondi di attesa tra un controllo del carico e il
#                       successivo quando la macchina e' sovraccarica (default: 30)
#   --nice-level N     Livello di nice per cp/extract_all.sh, 0-19, piu' alto
#                       = priorita' piu' bassa (default: 15)
#   --ionice-class N   Classe ionice: 1=realtime 2=best-effort 3=idle
#                       (default: 3, minimo impatto sul disco)
#   --no-throttle      Disattiva controllo carico e nice/ionice (comportamento
#                       "a tutta velocita'", come prima)
#
#   --help             Mostra questo messaggio
#
# ESEMPIO:
#   ./process_air_names.sh air_names.csv --variable T_2M
#   ./process_air_names.sh air_names.csv --start 1 --end 12 --dry-run
#   ./process_air_names.sh air_names.csv --max-load 4 --nice-level 19
#
# Per lanciarlo in background, sopravvivendo alla chiusura del terminale,
# usa lo script di avvio incluso: ./avvia_batch.sh air_names.csv [opzioni]

set -uo pipefail

# ============================================================
# FUNZIONI DI OUTPUT
# ============================================================

print_info()    { echo -e "\033[1;34m[INFO]\033[0m $1"; }
print_success() { echo -e "\033[1;32m[OK]\033[0m $1"; }
print_error()   { echo -e "\033[1;31m[ERRORE]\033[0m $1"; }
print_warning() { echo -e "\033[1;33m[ATTENZIONE]\033[0m $1"; }

print_header() {
    echo ""
    echo "============================================================"
    echo "  $1"
    echo "============================================================"
}

show_help() {
    sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
}

# ============================================================
# ARGOMENTI
# ============================================================

if [ $# -lt 1 ]; then
    show_help
    exit 1
fi

CSV_FILE="$1"
shift

START_LINE=1
END_LINE=""
VARIABLE="T_2M"
OUTPUT_BASE="extracted_points"
TMP_DIR=""
KEEP_TMP="no"
DRY_RUN="no"

# Numero di core disponibili, usato come default per --max-load
if command -v nproc &> /dev/null; then
    DEFAULT_CORES=$(nproc)
else
    DEFAULT_CORES=4
fi

MAX_LOAD="$DEFAULT_CORES"
CHECK_INTERVAL=30
NICE_LEVEL=15
IONICE_CLASS=3
THROTTLE="yes"

while [ $# -gt 0 ]; do
    case "$1" in
        --start)          START_LINE="$2"; shift 2 ;;
        --end)            END_LINE="$2"; shift 2 ;;
        --variable)       VARIABLE="$2"; shift 2 ;;
        --output-base)    OUTPUT_BASE="$2"; shift 2 ;;
        --tmp-dir)        TMP_DIR="$2"; shift 2 ;;
        --keep-tmp)       KEEP_TMP="yes"; shift ;;
        --dry-run)        DRY_RUN="yes"; shift ;;
        --max-load)       MAX_LOAD="$2"; shift 2 ;;
        --check-interval) CHECK_INTERVAL="$2"; shift 2 ;;
        --nice-level)     NICE_LEVEL="$2"; shift 2 ;;
        --ionice-class)   IONICE_CLASS="$2"; shift 2 ;;
        --no-throttle)    THROTTLE="no"; shift ;;
        --help)           show_help; exit 0 ;;
        *) print_error "Opzione sconosciuta: $1"; show_help; exit 1 ;;
    esac
done

# Prefisso di comando per bassa priorita' CPU/IO
RUN_PREFIX=""
if [ "$THROTTLE" = "yes" ]; then
    if command -v ionice &> /dev/null; then
        RUN_PREFIX="ionice -c${IONICE_CLASS} nice -n ${NICE_LEVEL}"
    elif command -v nice &> /dev/null; then
        RUN_PREFIX="nice -n ${NICE_LEVEL}"
    fi
    # Abbassa anche la priorita' dello script stesso, per coerenza
    renice -n "$NICE_LEVEL" -p $$ > /dev/null 2>&1
fi

if [ ! -f "$CSV_FILE" ]; then
    print_error "File CSV non trovato: $CSV_FILE"
    exit 1
fi

if [ ! -x "./extract_all.sh" ] && [ ! -f "./extract_all.sh" ]; then
    print_error "extract_all.sh non trovato nella directory corrente."
    exit 1
fi

# ============================================================
# PREPARA DIRECTORY TEMPORANEA
# ============================================================

if [ -z "$TMP_DIR" ]; then
    TMP_DIR=$(mktemp -d /tmp/air_names_tmp.XXXXXX)
else
    mkdir -p "$TMP_DIR"
fi
print_info "Directory temporanea: $TMP_DIR"

cleanup() {
    if [ "$KEEP_TMP" = "no" ]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

mkdir -p "$OUTPUT_BASE"

# ============================================================
# FUNZIONE: ricava scenario, anno, mese, prefisso dal path
# ============================================================
#
# Esempio path:
#   /worklimate/archive_data/COSMO-CLM/historical/COSMO-CLM_historical_air_temperature_198101.nc
#   /worklimate/archive_data/COSMO-CLM/rcp45/COSMO-CLM_rcp45_air_temperature_202101.nc
#   /worklimate/archive_data/COSMO-CLM/rcp85/COSMO-CLM_rcp85_air_temperature_205401.nc

parse_scenario_prefix() {
    local scenario="$1"
    case "$scenario" in
        historical) echo "H" ;;
        rcp45)       echo "R45" ;;
        rcp85)       echo "R85" ;;
        *)           echo "$scenario" ;;
    esac
}

# ============================================================
# FUNZIONE: attende se il carico della macchina e' troppo alto
# ============================================================
# Legge il loadavg a 1 minuto da /proc/loadavg e, se supera MAX_LOAD,
# resta in attesa (ricontrollando ogni CHECK_INTERVAL secondi) prima
# di procedere con il file successivo.

get_load1() {
    awk '{print $1}' /proc/loadavg 2>/dev/null
}

wait_for_load() {
    [ "$THROTTLE" = "no" ] && return 0
    [ ! -f /proc/loadavg ] && return 0

    local load1 waited=0
    load1=$(get_load1)

    while awk -v l="$load1" -v m="$MAX_LOAD" 'BEGIN{exit !(l>m)}'; do
        if [ "$waited" -eq 0 ]; then
            print_warning "Carico macchina alto (loadavg=$load1 > max=$MAX_LOAD), attendo..."
        fi
        sleep "$CHECK_INTERVAL"
        waited=$((waited + CHECK_INTERVAL))
        load1=$(get_load1)
    done

    if [ "$waited" -gt 0 ]; then
        print_info "Carico rientrato (loadavg=$load1), riprendo l'elaborazione (atteso ${waited}s)"
    fi
}

# ============================================================
# LETTURA CSV
# ============================================================
# Formato atteso:
#   "","x"
#   "1","/worklimate/.../COSMO-CLM_historical_air_temperature_198101.nc"
#   ...

TOTAL_LINES=$(tail -n +2 "$CSV_FILE" | wc -l)
if [ "$TOTAL_LINES" -eq 0 ]; then
    print_error "File CSV vuoto (nessuna riga dati): $CSV_FILE"
    exit 1
fi

if [ -z "$END_LINE" ]; then
    END_LINE=$TOTAL_LINES
fi

print_header "ELABORAZIONE BATCH FILE COSMO-CLM"
print_info "CSV sorgente: $CSV_FILE"
print_info "Totale file: $TOTAL_LINES"
print_info "Righe da elaborare: $START_LINE-$END_LINE"
print_info "Variabile: $VARIABLE"
print_info "Output base: $OUTPUT_BASE"
if [ "$THROTTLE" = "yes" ]; then
    print_info "Throttling attivo: max-load=$MAX_LOAD, nice=$NICE_LEVEL, ionice-classe=$IONICE_CLASS, check-interval=${CHECK_INTERVAL}s"
else
    print_warning "Throttling disattivato (--no-throttle): nessun limite di carico/priorita'"
fi
[ "$DRY_RUN" = "yes" ] && print_warning "Modalita DRY-RUN: nessuna copia/estrazione reale"
echo ""

SUCCESS=0
FAIL=0
SKIPPED=0
CURRENT=0

# Log riepilogo
SUMMARY_CSV="$OUTPUT_BASE/riepilogo_batch.csv"
echo "riga,scenario,anno_mese,file_sorgente,suffisso,stato" > "$SUMMARY_CSV"

# Legge il CSV riga per riga, gestendo i campi tra virgolette
while IFS=',' read -r idx_raw path_raw; do

    CURRENT=$((CURRENT + 1))

    if [ "$CURRENT" -lt "$START_LINE" ] || [ "$CURRENT" -gt "$END_LINE" ]; then
        continue
    fi

    # Rimuove virgolette
    idx=$(echo "$idx_raw" | tr -d '"' | xargs)
    path=$(echo "$path_raw" | tr -d '"' | xargs)

    if [ -z "$path" ]; then
        print_warning "[$CURRENT/$TOTAL_LINES] Riga vuota, salto"
        SKIPPED=$((SKIPPED + 1))
        continue
    fi

    filename=$(basename "$path")

    # Estrae anno_mese: ultime 6 cifre prima di .nc
    yearmonth=$(echo "$filename" | grep -oE '[0-9]{6}\.nc$' | sed 's/\.nc$//')

    # Estrae lo scenario dal path (cartella genitore)
    scenario=$(echo "$path" | grep -oE '/(historical|rcp45|rcp85)/' | tr -d '/')

    if [ -z "$yearmonth" ] || [ -z "$scenario" ]; then
        print_error "[$CURRENT/$TOTAL_LINES] Impossibile determinare scenario/data da: $filename"
        echo "$CURRENT,,,$path,,ERRORE_PARSING" >> "$SUMMARY_CSV"
        FAIL=$((FAIL + 1))
        continue
    fi

    prefix=$(parse_scenario_prefix "$scenario")
    var_lc=$(echo "$VARIABLE" | tr '[:upper:]' '[:lower:]' | tr -d '_')
    suffix="${prefix}_${var_lc}_${yearmonth}"

    scenario_outdir="$OUTPUT_BASE/$scenario"
    tmp_file="$TMP_DIR/$filename"

    if [ "$DRY_RUN" = "yes" ]; then
        echo -n "[$CURRENT/$TOTAL_LINES] $scenario $yearmonth ($filename)... "
        echo "DRY-RUN"
        echo "cp \"$path\" \"$tmp_file\""
        echo "$RUN_PREFIX ./extract_all.sh \"$tmp_file\" \"$suffix\" --variable $VARIABLE --output-dir \"$scenario_outdir\""
        echo "$CURRENT,$scenario,$yearmonth,$path,$suffix,DRY_RUN" >> "$SUMMARY_CSV"
        continue
    fi

    # Se la macchina e' troppo carica, attende prima di procedere
    wait_for_load

    echo -n "[$CURRENT/$TOTAL_LINES] $scenario $yearmonth ($filename)... "

    # Copia il file sorgente in locale/temporaneo (a bassa priorita' IO)
    if ! $RUN_PREFIX cp "$path" "$tmp_file" 2>/dev/null; then
        echo "FALLITO (copia)"
        print_error "Copia fallita per: $path"
        echo "$CURRENT,$scenario,$yearmonth,$path,$suffix,ERRORE_COPIA" >> "$SUMMARY_CSV"
        FAIL=$((FAIL + 1))
        continue
    fi

    mkdir -p "$scenario_outdir"

    # Lancia extract_all.sh sul file temporaneo (a bassa priorita' CPU/IO)
    if $RUN_PREFIX ./extract_all.sh "$tmp_file" "$suffix" --variable "$VARIABLE" --output-dir "$scenario_outdir" > "$TMP_DIR/${suffix}.log" 2>&1; then
        echo "OK"
        SUCCESS=$((SUCCESS + 1))
        echo "$CURRENT,$scenario,$yearmonth,$path,$suffix,OK" >> "$SUMMARY_CSV"
    else
        echo "FALLITO (estrazione)"
        print_error "Estrazione fallita per: $filename (vedi $TMP_DIR/${suffix}.log)"
        echo "$CURRENT,$scenario,$yearmonth,$path,$suffix,ERRORE_ESTRAZIONE" >> "$SUMMARY_CSV"
        FAIL=$((FAIL + 1))
    fi

    # Rimuove subito il file temporaneo copiato per risparmiare spazio
    if [ "$KEEP_TMP" = "no" ]; then
        rm -f "$tmp_file"
    fi

done < <(tail -n +2 "$CSV_FILE")

echo ""
echo "============================================================"
echo "RIEPILOGO BATCH:"
echo "  Successi: $SUCCESS"
echo "  Falliti:  $FAIL"
echo "  Saltati:  $SKIPPED"
echo "  Riepilogo salvato in: $SUMMARY_CSV"
echo "============================================================"

print_success "Elaborazione batch completata!"
