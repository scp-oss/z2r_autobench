# Свои выходы: отбор по реальной скорости

ТСПУ периодически режет то TLS, то Reality, поэтому выход считается рабочим, только если через него реально скачиваются
данные: временный xray на каждый выход, `generate_204` + скачивание 4 МБ, порог ≥ 3 Мбит/с, медиана по последним прогонам.

## exits-local — без 3x-ui (VPS)
Раз в час (`exits-local.timer`):
- качает подписку по `/etc/exits-local/sub.json` (пример — `sub.example.json`: `url`, `hwid`, `ua`);
- разбирает vless-ссылки в выходы xray (Reality, gRPC, mlkem, pinnedPeerCertSha256, finalmask и т. п.);
- проверяет каждый и пишет `/etc/exits-local/config.json`: балансиры `EXIT-FAST` (12 быстрых, не больше 6 на тип протокола)
  и `EXIT-<страна>`; если рабочих 0 — оставляет прежний состав;
- если настроен ytfb (`/etc/ytfb/exit.json`), запускает `ytfb-sync`.

Лог `/var/log/exits-local.log`, отчёт `/var/lib/exits-local/report.json`. xray берётся из `/etc/ytfb/xray.env`.

```
install -m755 exits-local.py /usr/local/sbin/; install -m644 systemd/exits-local.* /etc/systemd/system/
install -d -m700 /etc/exits-local; cp sub.example.json /etc/exits-local/sub.json; chmod 600 /etc/exits-local/sub.json  # заполнить
systemctl daemon-reload; systemctl enable --now exits-local.timer
```

## allvpn-bal — балансиры 3x-ui
То же для сервера с 3x-ui: выходы из подписок (теги с префиксами `sub_prefixes`) и свои узлы (`own_prefixes`, только в FAST),
пересобирает в шаблоне xray балансиры `ALLVPN-<страна>` и `ALLVPN-FAST` и перезапускает контейнер 3x-ui — только если состав изменился.
Настройки — `/etc/allvpn-bal.json` (пример — `allvpn-bal.example.json`: путь к `x-ui.db`, имя контейнера, префиксы). `--dry` — без записи.
