#!/usr/bin/env bash
# Установка / обновление бота статистики на Linux-сервер (systemd).
#
#   sudo ./deploy/install.sh              — установить или обновить
#   sudo ./deploy/install.sh --uninstall  — удалить сервисы (данные остаются)
#
# Переменные: APP_DIR (/opt/tgstats), APP_USER (tgstats), BOT_TOKEN, ADMIN_IDS —
# если заданы, вопросы не задаются (удобно для автоматической установки).
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/tgstats}"
APP_USER="${APP_USER:-tgstats}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN=/usr/local/bin/tgstats

c_green='\033[1;32m'; c_yellow='\033[1;33m'; c_red='\033[1;31m'; c_off='\033[0m'
info() { echo -e "${c_green}==>${c_off} $*"; }
warn() { echo -e "${c_yellow}!!${c_off} $*"; }
die()  { echo -e "${c_red}xx${c_off} $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Запустите от root: sudo $0"
command -v systemctl >/dev/null || die "Нужен systemd. Без него используйте Docker (см. README)."

if [[ "${1:-}" == "--uninstall" ]]; then
    systemctl disable --now tgstats-bot tgstats-userbot 2>/dev/null || true
    rm -f /etc/systemd/system/tgstats-bot.service /etc/systemd/system/tgstats-userbot.service "$BIN"
    systemctl daemon-reload
    info "Сервисы удалены. Код и данные остались в $APP_DIR (удалите вручную при необходимости)."
    exit 0
fi

# ------------------------------------------------------------------ зависимости
info "Проверяю Python…"
need_pkgs=0
if ! command -v python3 >/dev/null; then need_pkgs=1;
elif ! python3 -c 'import venv, ensurepip' 2>/dev/null; then need_pkgs=1; fi
if [[ $need_pkgs -eq 1 ]]; then
    info "Устанавливаю python3 и venv…"
    if command -v apt-get >/dev/null; then
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip
    elif command -v dnf >/dev/null; then dnf install -y -q python3 python3-pip
    elif command -v yum >/dev/null; then yum install -y -q python3 python3-pip
    elif command -v pacman >/dev/null; then pacman -Sy --noconfirm python python-pip
    elif command -v apk >/dev/null; then apk add --no-cache python3 py3-pip
    else die "Не знаю, как установить Python на этой системе — поставьте python3 (>=3.10) с venv вручную."; fi
fi
python3 - <<'EOF' || die "Нужен Python 3.10 или новее"
import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)
EOF

# ------------------------------------------------------------------ пользователь и код
if ! id "$APP_USER" >/dev/null 2>&1; then
    info "Создаю системного пользователя $APP_USER"
    useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER" 2>/dev/null \
        || useradd -r -d "$APP_DIR" -s /sbin/nologin "$APP_USER"
fi

info "Копирую файлы в $APP_DIR"
mkdir -p "$APP_DIR" "$APP_DIR/data"
if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
    tar -C "$SRC_DIR" --exclude=.git --exclude=data --exclude=.env --exclude=.venv \
        --exclude='__pycache__' --exclude=.pytest_cache --exclude='*.session' -cf - . | tar -C "$APP_DIR" -xf -
fi

info "Создаю виртуальное окружение и ставлю зависимости (1–2 минуты)…"
[[ -x "$APP_DIR/.venv/bin/python" ]] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# ------------------------------------------------------------------ .env
set_env() {  # set_env KEY VALUE
    local key="$1" value="$2"
    if grep -q "^${key}=" "$APP_DIR/.env"; then
        local escaped; escaped=$(printf '%s' "$value" | sed -e 's/[\/&|]/\\&/g')
        sed -i "s|^${key}=.*|${key}=${escaped}|" "$APP_DIR/.env"
    else
        echo "${key}=${value}" >> "$APP_DIR/.env"
    fi
}

if [[ ! -f "$APP_DIR/.env" ]]; then
    info "Создаю конфиг $APP_DIR/.env"
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    if [[ -z "${BOT_TOKEN:-}" && -t 0 ]]; then
        read -rp "Токен бота от @BotFather: " BOT_TOKEN
    fi
    [[ -n "${BOT_TOKEN:-}" ]] && set_env BOT_TOKEN "$BOT_TOKEN"
    if [[ -z "${ADMIN_IDS:-}" && -t 0 ]]; then
        read -rp "Ваш Telegram ID (необязательно, Enter — пропустить): " ADMIN_IDS || true
    fi
    [[ -n "${ADMIN_IDS:-}" ]] && set_env ADMIN_IDS "$ADMIN_IDS"
    tz=$(timedatectl show -p Timezone --value 2>/dev/null || true)
    [[ -n "$tz" && "$tz" != "Etc/UTC" ]] && set_env TZ "$tz"
fi
set_env DATA_DIR "$APP_DIR/data"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

if grep -q '^BOT_TOKEN=123456:ABC' "$APP_DIR/.env" || ! grep -q '^BOT_TOKEN=.\+' "$APP_DIR/.env"; then
    warn "BOT_TOKEN не задан. Впишите его в $APP_DIR/.env и выполните: sudo systemctl restart tgstats-bot"
fi

# ------------------------------------------------------------------ systemd
unit() {  # unit NAME COMMAND DESCRIPTION
    cat > "/etc/systemd/system/$1.service" <<EOF
[Unit]
Description=$3
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python -m tgstats --env $APP_DIR/.env $2
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
Environment=MPLCONFIGDIR=$APP_DIR/data/.matplotlib
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$APP_DIR/data

[Install]
WantedBy=multi-user.target
EOF
}
info "Настраиваю systemd"
unit tgstats-bot bot "Telegram chat statistics bot"
unit tgstats-userbot userbot "Telegram chat statistics userbot (deleted messages)"
systemctl daemon-reload

# ------------------------------------------------------------------ утилита tgstats
cat > "$BIN" <<EOF
#!/usr/bin/env bash
# Управление ботом статистики. tgstats help — список команд.
APP_DIR="$APP_DIR"; APP_USER="$APP_USER"
[[ \$EUID -eq 0 ]] || exec sudo "\$0" "\$@"
as_app() { runuser -u "\$APP_USER" -- "\$@"; }
run() { cd "\$APP_DIR" && as_app "\$APP_DIR/.venv/bin/python" -m tgstats --env "\$APP_DIR/.env" "\$@"; }
case "\${1:-help}" in
  status)   systemctl --no-pager status tgstats-bot tgstats-userbot ;;
  logs)     journalctl -u "tgstats-\${2:-bot}" -f -n 100 ;;
  restart)  systemctl restart tgstats-bot; systemctl is-enabled -q tgstats-userbot && systemctl restart tgstats-userbot; echo "перезапущено" ;;
  start)    systemctl start tgstats-bot ;;
  stop)     systemctl stop tgstats-bot tgstats-userbot ;;
  config)   \${EDITOR:-nano} "\$APP_DIR/.env" && systemctl restart tgstats-bot ;;
  userbot-enable)  systemctl enable --now tgstats-userbot && echo "userbot запущен" ;;
  userbot-disable) systemctl disable --now tgstats-userbot ;;
  backup)   f="\$HOME/tgstats-\$(date +%F-%H%M).db"; as_app "\$APP_DIR/.venv/bin/python" -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)" "\$APP_DIR/data/tgstats.db" /tmp/tgstats-backup.db && mv /tmp/tgstats-backup.db "\$f" && echo "копия: \$f" ;;
  help|-h|--help)
    cat <<'HELP'
tgstats status            состояние сервисов
tgstats logs [userbot]    логи (Ctrl+C — выход)
tgstats restart|start|stop
tgstats config            открыть .env в редакторе и перезапустить
tgstats backup            резервная копия базы в домашнюю папку

Необязательный userbot (мгновенные уведомления об удалении):
tgstats userbot-login     войти в аккаунт (телефон + код)
tgstats userbot-enable    запустить userbot как сервис
tgstats userbot-chats     список групп аккаунта с ID
tgstats import-history <ID|@username> [-n N]   выгрузить историю
tgstats import-json /путь/result.json [--chat-id ID]  импорт экспорта Telegram Desktop
HELP
    ;;
  *) run "\$@" ;;
esac
EOF
chmod 755 "$BIN"

systemctl enable tgstats-bot >/dev/null 2>&1
systemctl restart tgstats-bot
if systemctl is-enabled -q tgstats-userbot 2>/dev/null; then systemctl restart tgstats-userbot; fi

sleep 3
if systemctl is-active -q tgstats-bot; then
    info "Бот запущен ✅"
else
    warn "Бот не запустился — смотрите: journalctl -u tgstats-bot -n 50"
fi
cat <<EOF

Готово. Дальше:
  1. Создайте приватный канал и добавьте бота туда администратором
     (права: публиковать и удалять сообщения). Это служебное хранилище:
     через него бот загружает старую историю и находит удалённые сообщения.
  2. Добавьте бота в группу и сделайте администратором.
     Он сразу начнёт загружать историю; прогресс — команда /status в группе.

Управление:     tgstats help
Логи:           tgstats logs
Конфиг:         tgstats config   (файл $APP_DIR/.env)
Обновление:     git pull && sudo ./deploy/install.sh
EOF
