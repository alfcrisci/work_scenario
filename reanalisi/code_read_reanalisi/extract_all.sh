#!/bin/bash
# extract_points.sh - Estrae i punti da un file GRIB2
# Utilizzo: ./extract_points.sh <nome_file> <suffisso>

# ============================================================
# FUNZIONI
# ============================================================

print_info() {
    echo -e "\033[1;34m??  $1\033[0m"
}

print_success() {
    echo -e "\033[1;32m? $1\033[0m"
}

print_error() {
    echo -e "\033[1;31m? $1\033[0m"
}

print_warning() {
    echo -e "\033[1;33m??  $1\033[0m"
}

print_header() {
    echo ""
    echo "============================================================"
    echo "  $1"
    echo "============================================================"
}

show_help() {
    cat << EOF
Utilizzo: $0 <nome_file> <suffisso> [opzioni]

ARGOMENTI:
  nome_file    Nome del file GRIB2 di input (es. moloch_2008_t2m.grib2)
  suffisso     Suffisso per i file di output (es. 2008, 2024, forecast)

OPZIONI:
  --start N        Inizia dalla riga N (default: 1)
  --end N          Termina alla riga N (default: tutte)
  --variable VAR   Nome della variabile da estrarre (default: 2t)
  --no-var         Non usare -selvar (estrai tutte le variabili)
  --output-dir DIR Directory di output (default: extracted_points)
  --list           Mostra la lista dei punti senza estrarre
  --dry-run        Mostra i comandi senza eseguirli
  --help           Mostra questo messaggio

ESEMPI:
  # File: moloch_2008_t2m.grib2, suffisso: 2008
  $0 moloch_2008_t2m.grib2 2008

  # File: forecast_2024.grib2, suffisso: 2024
  $0 forecast_2024.grib2 2024

  # Solo prime 10 righe
  $0 moloch_2008_t2m.grib2 2008 --start 1 --end 10

  # Con variabile temperatura
  $0 moloch_2008_t2m.grib2 2008 --variable temperature
EOF
}

# ============================================================
# FUNZIONE PER PULIRE I NOMI
# ============================================================

clean_name() {
    local name="$1"
    # Sostituisci spazi con underscore
    name=$(echo "$name" | sed 's/ /_/g')
    # Rimuovi apostrofi
    name=$(echo "$name" | sed "s/'//g")
    # Rimuovi slash
    name=$(echo "$name" | sed 's/\//_/g')
    # Rimuovi parentesi
    name=$(echo "$name" | sed 's/(//g' | sed 's/)//g')
    # Sostituisci caratteri accentati
    name=$(echo "$name" | sed 's/è/e/g' | sed 's/é/e/g' | sed 's/à/a/g' | sed 's/ì/i/g' | sed 's/ò/o/g' | sed 's/ù/u/g')
    echo "$name"
}

# ============================================================
# MAIN
# ============================================================

main() {
    # Verifica argomenti minimi
    if [ $# -lt 2 ]; then
        show_help
        exit 1
    fi
    
    # Leggi argomenti obbligatori
    INPUT_FILE="$1"
    SUFFIX="$2"
    shift 2
    
    # Opzioni di default
    START_LINE=1
    END_LINE=""
    VARIABLE="2t"
    USE_VAR="yes"
    OUTPUT_DIR="extracted_points"
    LIST_ONLY="no"
    DRY_RUN="no"
    
    # Analizza opzioni
    while [ $# -gt 0 ]; do
        case "$1" in
            --start)
                START_LINE="$2"
                shift 2
                ;;
            --end)
                END_LINE="$2"
                shift 2
                ;;
            --variable)
                VARIABLE="$2"
                USE_VAR="yes"
                shift 2
                ;;
            --no-var)
                USE_VAR="no"
                shift
                ;;
            --output-dir)
                OUTPUT_DIR="$2"
                shift 2
                ;;
            --list)
                LIST_ONLY="yes"
                shift
                ;;
            --dry-run)
                DRY_RUN="yes"
                shift
                ;;
            --help)
                show_help
                exit 0
                ;;
            *)
                print_error "Opzione sconosciuta: $1"
                show_help
                exit 1
                ;;
        esac
    done
    
    # Verifica che CDO sia installato
    if ! command -v cdo &> /dev/null; then
        print_error "CDO non trovato! Installa con: sudo apt-get install cdo"
        exit 1
    fi
    
    # Verifica che il file di input esista
    if [ ! -f "$INPUT_FILE" ]; then
        print_error "File non trovato: $INPUT_FILE"
        exit 1
    fi
    
    # Verifica che il file CSV esista
    if [ ! -f "capoluoghi_province_italiani.csv" ]; then
        print_error "File capoluoghi_province_italiani.csv non trovato!"
        exit 1
    fi
    
    # Crea directory output
    mkdir -p "$OUTPUT_DIR"
    
    # Conta le righe totali
    TOTAL_LINES=$(tail -n +2 capoluoghi_province_italiani.csv 2>/dev/null | wc -l)
    
    if [ "$TOTAL_LINES" -eq 0 ]; then
        print_error "File capoluoghi_province_italiani.csv vuoto!"
        exit 1
    fi
    
    # Se END_LINE non è specificato, usa TOTAL_LINES
    if [ -z "$END_LINE" ]; then
        END_LINE=$TOTAL_LINES
    fi
    
    print_header "ESTRAZIONE CAPOLUOGHI ITALIANI"
    print_info "File GRIB2: $INPUT_FILE"
    print_info "Suffisso output: $SUFFIX"
    print_info "Totale punti: $TOTAL_LINES"
    print_info "Punti da elaborare: righe $START_LINE-$END_LINE"
    if [ "$USE_VAR" = "yes" ]; then
        print_info "Variabile: $VARIABLE"
    else
        print_info "Variabile: tutte"
    fi
    print_info "Output directory: $OUTPUT_DIR"
    echo ""
    
    # Se --list, mostra la lista e esci
    if [ "$LIST_ONLY" = "yes" ]; then
        echo "?? Lista punti:"
        tail -n +2 capoluoghi_province_italiani.csv | \
        awk -F',' '{
            gsub(/,/, ".", $6)
            gsub(/,/, ".", $5)
            gsub(/ /, "_", $1)
            gsub(/'\''/, "", $1)
            gsub(/\(/, "", $1)
            gsub(/\)/, "", $1)
            printf "%s (lon=%.6f, lat=%.6f) -> %s_%s.nc\n", $1, $6, $5, $1, "'"$SUFFIX"'"
        }' | head -n "$END_LINE" | tail -n +"$START_LINE"
        exit 0
    fi
    
    # Se --dry-run, mostra i comandi e esci
    if [ "$DRY_RUN" = "yes" ]; then
        echo "?? DRY RUN - Simulazione:"
        tail -n +2 capoluoghi_province_italiani.csv | \
        awk -F',' '{
            gsub(/,/, ".", $6)
            gsub(/,/, ".", $5)
            gsub(/ /, "_", $1)
            gsub(/'\''/, "", $1)
            gsub(/\(/, "", $1)
            gsub(/\)/, "", $1)
            printf "cdo -selvar,'"$VARIABLE"' -remapnn,lon=%.6f_lat=%.6f '"$INPUT_FILE"' '"$OUTPUT_DIR"'/%s_'"$SUFFIX"'.nc\n", $6, $5, $1
        }' | head -n "$END_LINE" | tail -n +"$START_LINE"
        exit 0
    fi
    
    echo "============================================================"
    echo ""
    
    # Variabili per statistiche
    SUCCESS=0
    FAIL=0
    CURRENT=0
    
    # Leggi il CSV e estrai ogni punto
    tail -n +2 capoluoghi_province_italiani.csv | \
    awk -F',' '{
        gsub(/,/, ".", $6)
        gsub(/,/, ".", $5)
        printf "%s|%.6f|%.6f\n", $1, $6, $5
    }' | while IFS='|' read -r nome lon lat; do
        
        CURRENT=$((CURRENT + 1))
        
        # Salta se fuori range
        if [ $CURRENT -lt $START_LINE ] || [ $CURRENT -gt $END_LINE ]; then
            continue
        fi
        
        # Pulisci il nome usando la funzione
        SAFE_NAME=$(clean_name "$nome")
        OUTPUT_FILE="$OUTPUT_DIR/${SAFE_NAME}_${SUFFIX}.nc"
        
        echo -n "[$CURRENT/$TOTAL_LINES] $nome... "
        
        # Costruisci il comando CDO
        local point_str="lon=${lon}_lat=${lat}"
        
        if [ "$USE_VAR" = "yes" ]; then
            if cdo -selvar,"$VARIABLE" -remapnn,"$point_str" "$INPUT_FILE" "$OUTPUT_FILE" 2>/dev/null; then
                echo "?"
                SUCCESS=$((SUCCESS + 1))
            elif cdo -remapnn,"$point_str" "$INPUT_FILE" "$OUTPUT_FILE" 2>/dev/null; then
                echo "? (senza var)"
                SUCCESS=$((SUCCESS + 1))
            else
                echo "?"
                FAIL=$((FAIL + 1))
            fi
        else
            if cdo -remapnn,"$point_str" "$INPUT_FILE" "$OUTPUT_FILE" 2>/dev/null; then
                echo "?"
                SUCCESS=$((SUCCESS + 1))
            else
                echo "?"
                FAIL=$((FAIL + 1))
            fi
        fi
    done
    
    echo ""
    echo "============================================================"
    echo "?? RIEPILOGO:"
    echo "  ? Successi: $SUCCESS"
    echo "  ? Falliti: $FAIL"
    echo "  ?? Output in: $OUTPUT_DIR/ (file con suffisso *_{$SUFFIX}.nc)"
    
    # Crea CSV di riepilogo
    CSV_FILE="$OUTPUT_DIR/riepilogo_${SUFFIX}.csv"
    echo "riga,nome,lon,lat,file_output,stato" > "$CSV_FILE"
    
    CURRENT=0
    tail -n +2 capoluoghi_province_italiani.csv | \
    awk -F',' '{
        gsub(/,/, ".", $6)
        gsub(/,/, ".", $5)
        printf "%s|%.6f|%.6f\n", $1, $6, $5
    }' | while IFS='|' read -r nome lon lat; do
        CURRENT=$((CURRENT + 1))
        if [ $CURRENT -lt $START_LINE ] || [ $CURRENT -gt $END_LINE ]; then
            continue
        fi
        SAFE_NAME=$(clean_name "$nome")
        OUTPUT_FILE="$OUTPUT_DIR/${SAFE_NAME}_${SUFFIX}.grib2"
        if [ -f "$OUTPUT_FILE" ]; then
            STATO="OK"
        else
            STATO="ERRORE"
        fi
        echo "$CURRENT,$nome,$lon,$lat,$OUTPUT_FILE,$STATO" >> "$CSV_FILE"
    done
    
    print_success "Riepilogo salvato in: $CSV_FILE"
    print_success "Elaborazione completata!"
}

# ============================================================
# ESECUZIONE
# ============================================================

main "$@"

exit 0