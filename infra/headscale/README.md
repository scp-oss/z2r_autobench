# Своя сеть Headscale с резервом

Основной сервер Headscale (docker, `--network host`, встроенный DERP) + резервные узлы, которые поднимают свою копию Headscale,
только когда все серверы выше по очереди не отвечают. Настройки сети — `/etc/hs-mesh.json` (одинаковый на всех узлах,
пример — `hs-mesh.example.json`): имя сервера и порт, зона DNS и ключ Cloudflare, резервные узлы по очереди
(`role`, имя DERP, порт DERP, команда ssh до узла, через сколько неудачных проверок запускаться). Роль узла — `/etc/hs-standby.role`.

| Файл | Где | Что |
|---|---|---|
| `hs-ddns.py` + `hs-ddns.timer` | основной | раз в 5 мин: A-записи `server` (основной + резервы с проброшенным портом) и DERP-узлов в Cloudflare |
| `hs-sync.sh` + `hs-sync.timer` | основной | раз в 5 мин: копия базы, ключей, конфига и сертификата на резервы (`hs-standby-receive`) |
| `hs-cert-renew.sh` + `.timer` | основной | раз в сутки: certbot DNS-01, при обновлении — перезапуск headscale и `derp-push.sh` |
| `derp-push.sh [install]` | основной | ставит/обновляет `derper` и сертификаты на DERP-узлах |
| `hs-standby-check.py` + `hs-standby.timer` | резервы | каждые 30 с: проверка серверов выше по очереди, запуск/остановка резервного Headscale |
| `hs-standby-receive` | резервы | приём копии; пока резерв активен — не перезаписывает |
| `tailscaled-hs.service`, `ths` | все узлы | второй tailscaled (сокет `/run/tailscale-hs.sock`, интерфейс `ths0`), не мешает основному Tailscale; `ths status` |

Общий модуль `hs_mesh.py` кладётся в `/usr/local/lib/hs-mesh/`. Секреты (ключ Cloudflare, пароль ssh) — в файлах, на которые
указывает `/etc/hs-mesh.json`, права 0600.
