#!/usr/bin/env bash
# omk oturumlar — aktif projeler için tmux + claude --remote-control oturumları.
# omk'den çağrılır: cmd_oturumlar "$@"  (bkz. docs: omk oturumlar -h)

oturumlar_usage() {
  cat <<'USAGE'
omk oturumlar [opsiyonlar]
omk oturumlar -p <proje> ["prompt"]
  Aktif projeler için claude-<klasör> tmux oturumu açar, `claude --remote-control`
  başlatır ve /omerkara-sdlc ile aktif görev listesini çeker (telefondan devam için).

  Aktif = ~/projects altında git deposu + CLAUDE.md'de Task API slug'ı + son N günde commit.
  Açık görevi (todo/in_progress) olmayan otomatik seçilenler atlanır; -i/-p ile
  istenenler her zaman açılır. API'ye ulaşılamazsa atlama yapılmaz.
  Slug: ``TASK_PROJECT=`x` `` ya da "Task API projesi: **`x`**" satırından okunur.

Opsiyonlar:
  -n            Sadece listele (dry-run)
  -d <gün>      Son N günde commit alanlar (varsayılan 14)
  -i a,b        Aktif listeye ek olarak bu klasörleri de aç (gün filtresi ve git şartı yok;
                CLAUDE.md'de slug yoksa klasör adı slug sayılır)
  -p a,b        SADECE bu klasörleri aç (-i ile aynı kurallar; açık görev şartı yok)
  -p a "metin"  /omerkara-sdlc bitince ardından bu prompt'u gönder (oturum zaten
                açıksa doğrudan ona gönderir). -pr "metin" biçimi de olur.
  -l            Açık claude-* oturumlarını listele
  -k [a,b]      claude-* oturumlarını kapat (ad verilirse yalnız onlar)
  -h            Yardım
Ortam: PROJECTS_ROOT (~/projects), CLAUDE_BOOT_DELAY (8 sn),
CLAUDE_IDLE_TIMEOUT (300 sn), TASK_TOKEN (zorunlu)
USAGE
}

# Projede açık (todo + in_progress) görev sayısı; API'ye ulaşılamazsa boş döner (atlama yapılmaz).
oturumlar_acik_gorev() { # slug
  curl -s -m 15 -A omk -H "X-Task-Token: $TASK_TOKEN" \
    "${TASK_API:-https://tasks.omerkara.com/api/v1}/tasks?project=$1" 2>/dev/null \
    | python3 -c 'import sys,json
try:
    d=json.load(sys.stdin,strict=False)
    print(len(d) if isinstance(d,list) else "")
except Exception:
    print("")' 2>/dev/null
}

# Claude boşa çıkana kadar bekler (üst üste 3 kontrol "esc to interrupt" yok).
# Onay penceresi açıksa ya da süre dolarsa 1 döner: Enter yanlışlıkla bir şeyi onaylamasın.
oturumlar_bosta_bekle() { # oturum
  local bitis bos=0 ekran
  bitis=$(( $(date +%s) + ${CLAUDE_IDLE_TIMEOUT:-300} ))
  while [ "$(date +%s)" -lt "$bitis" ]; do
    sleep 2
    ekran=$(tmux capture-pane -t "=$1:" -p 2>/dev/null) || return 1
    case "$ekran" in
      *"esc to interrupt"*|*"Do you want to"*|*"Esc to cancel"*) bos=0 ;;
      *) bos=$((bos+1)); [ "$bos" -ge 3 ] && return 0 ;;
    esac
  done
  return 1
}

# Prompt'u yapıştırma olarak gönderir (çok satırlı metin erken gönderilmez).
oturumlar_prompt_gonder() { # oturum metin
  if ! oturumlar_bosta_bekle "$1"; then
    echo "gönderilemedi: $1 meşgul ya da onay bekliyor — prompt'u elle yaz"; return 1
  fi
  printf '%s' "$2" | tmux load-buffer -b omk-prompt -
  tmux paste-buffer -d -p -b omk-prompt -t "=$1:"
  sleep 1
  tmux send-keys -t "=$1:" Enter
  echo "prompt gönderildi: $1"
}

cmd_oturumlar() {
  local ROOT="${PROJECTS_ROOT:-$HOME/projects}" GUN=14 DRY=0 KILL=0 LIST=0 ONLY="" INC="" KILLSET=""
  local GECIKME="${CLAUDE_BOOT_DELAY:-8}" o
  local PROMPT="" a
  local ARGS=()
  while [ $# -gt 0 ]; do
    if [ "$1" = "-pr" ]; then
      [ $# -ge 2 ] || die "-pr bir prompt bekliyor"
      PROMPT=$2; shift 2
    else
      ARGS+=("$1"); shift
    fi
  done
  set -- ${ARGS[@]+"${ARGS[@]}"}
  OPTIND=1
  while getopts "nld:i:p:k:h" o; do
    case $o in
      n) DRY=1 ;; l) LIST=1 ;; d) GUN=$OPTARG ;; i) INC=$OPTARG ;; p) ONLY=$OPTARG ;;
      k) KILL=1; KILLSET=$OPTARG ;; h) oturumlar_usage; return 0 ;; *) oturumlar_usage; return 1 ;;
    esac
  done
  shift $((OPTIND-1))
  [ $# -gt 0 ] && PROMPT="${PROMPT:+$PROMPT }$*"
  if [ -n "$PROMPT" ] && [ -z "$ONLY" ]; then
    die "prompt yalnızca -p <proje> ile kullanılır"
  fi
  # '-k' argümansız kullanılabilsin diye: omk oturumlar -k ""  ya da  -k all
  [ "$KILLSET" = "all" ] && KILLSET=""

  command -v tmux >/dev/null || die "tmux yok (brew install tmux)"
  command -v claude >/dev/null || die "claude yok"

  if [ "$LIST" = 1 ]; then
    tmux ls 2>/dev/null | grep '^claude-' || echo "claude oturumu yok"; return 0
  fi
  if [ "$KILL" = 1 ]; then
    local s n
    tmux ls -F '#S' 2>/dev/null | grep '^claude-' | while read -r s; do
      if [ -n "$KILLSET" ]; then
        case ",$KILLSET," in *",${s#claude-},"*) ;; *) continue ;; esac
      fi
      tmux kill-session -t "$s" && echo "kapatıldı: $s"
    done
    return 0
  fi

  [ -n "${TASK_TOKEN:-}" ] || die "TASK_TOKEN ortamda yok (omk setup / yeni kabuk aç)"

  local esik acilan=0 dir ad slug son oturum s n
  local YENI=() MEVCUT=() HEDEF=()
  esik=$(( $(date +%s) - GUN*86400 ))

  # adı verilen ama bulunamayan klasörleri sessizce geçme
  local istenen
  for istenen in $(echo "$ONLY,$INC" | tr ',' ' '); do
    [ -d "$ROOT/$istenen" ] || echo "bulunamadı: $ROOT/$istenen"
  done

  for dir in "$ROOT"/*/; do
    dir=${dir%/}; ad=$(basename "$dir")
    local secili=0
    [ -n "$ONLY" ] && { case ",$ONLY," in *",$ad,"*) secili=1 ;; *) continue ;; esac; }
    [ -n "$INC" ] && case ",$INC," in *",$ad,"*) secili=1 ;; esac

    # git şartı yalnız otomatik seçim için; adı verilen klasör her zaman açılır
    [ "$secili" = 1 ] || [ -d "$dir/.git" ] || continue

    slug=""
    if [ -f "$dir/CLAUDE.md" ]; then
      slug=$(grep -o 'TASK_PROJECT=`[^`]*`' "$dir/CLAUDE.md" | head -1 | sed 's/.*=`\(.*\)`/\1/' || true)
      [ -n "$slug" ] || slug=$(grep -o 'Task API projesi: \*\*`[^`]*`' "$dir/CLAUDE.md" | head -1 | sed 's/.*`\(.*\)`/\1/' || true)
    fi
    if [ "$secili" = 1 ]; then
      [ -n "$slug" ] || slug="$ad"            # açıkça istenen proje: slug yoksa klasör adı
    else
      [ -n "$slug" ] || continue
      son=$(git -C "$dir" log -1 --format=%ct 2>/dev/null || echo 0)
      [ "$son" -ge "$esik" ] || continue
      n=$(oturumlar_acik_gorev "$slug")
      if [ "$n" = "0" ]; then echo "atlandı: $ad ($slug) — açık görev yok"; continue; fi
    fi

    oturum="claude-$(echo "$ad" | tr -c 'A-Za-z0-9_\n-' '-')"
    HEDEF+=("$oturum")
    if tmux has-session -t "=$oturum" 2>/dev/null; then
      if [ -n "$PROMPT" ]; then
        echo "var:    $oturum (prompt bu oturuma gidecek)"; MEVCUT+=("$oturum")
      else
        echo "var:    $oturum (atlandı)"
      fi
      continue
    fi
    if [ "$DRY" = 1 ]; then
      echo "açılırdı: $oturum  ($slug, son commit $(git -C "$dir" log -1 --format=%cr 2>/dev/null || echo yok))"; continue
    fi
    tmux new-session -d -s "$oturum" -c "$dir" \
      -e "TASK_PROJECT=$slug" -e "TASK_TOKEN=$TASK_TOKEN" \
      ${TASK_API:+-e "TASK_API=$TASK_API"} \
      "claude --remote-control '$ad'"
    acilan=$((acilan+1)); YENI+=("$oturum")
    echo "açıldı: $oturum  (TASK_PROJECT=$slug)"
  done

  if [ "$DRY" = 1 ]; then
    [ -z "$PROMPT" ] || echo "gönderilecek prompt: $PROMPT"
    return 0
  fi
  if [ "$acilan" -gt 0 ]; then
    sleep "$GECIKME"
    for s in "${YENI[@]}"; do tmux send-keys -t "=$s:" "/omerkara-sdlc" Enter; done
  fi
  if [ -n "$PROMPT" ]; then
    for s in ${YENI[@]+"${YENI[@]}"} ${MEVCUT[@]+"${MEVCUT[@]}"}; do
      oturumlar_prompt_gonder "$s" "$PROMPT" || true
    done
  fi
  echo
  if [ -n "$ONLY" ]; then
    # -p: yalnız istenen oturumları göster
    for s in ${HEDEF[@]+"${HEDEF[@]}"}; do tmux ls 2>/dev/null | grep "^$s:" || true; done
  else
    tmux ls 2>/dev/null | grep '^claude-' || echo "claude oturumu yok"
  fi
  echo "Bağlan: tmux attach -t claude-<proje>   |   Telefon: Claude uygulaması > Code oturumları"
}
