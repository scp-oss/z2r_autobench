# tspu-map — где стоит ТСПУ, как себя ведёт и когда его обновили

Модуль Zenith. Даёт LLM-агенту факты о ТСПУ на пути провайдера, чтобы он выбирал стратегию по ним, а не перебором.

## Части
| Файл | Где работает | Что делает |
|---|---|---|
| `receiver/tspu_rx.py` + `tspu-rx.service` | VPS за рубежом | Слушает TCP-порты (по умолчанию 47400, 8443), **ничего не отвечает** и пишет каждый входящий пакет и что пришло в приложение. Лёгкий: BPF в ядре, ~6 МБ ОЗУ |
| `probe/ttlprobe.py` | узел у провайдера (root) | Сырой TCP: ClientHello с TTL=N или «испорченный» (`FOOL=badsum|md5`), разрезанный (`SEG=40`), потом продолжение. Мимо zapret по метке 0x40000000 |
| `probe/node_fp.py` | узел у провайдера (root) | Отпечаток за 3–4 мин: набор SNI, сигнатура поддельного RST, badsum/md5, сборка разбитого ClientHello |
| `tspu_fp.py` + `systemd/tspu-fp.*` | управляющий хост | Раз в сутки гонит `node_fp.py` на всех узлах (код уезжает внутри скрипта, на узлах ничего не ставится), читает лог приёмника, считает признаки и хеш отпечатка, ведёт поколения, обновляет карту |
| `map/index.html` | любой веб-сервер | Карта на Leaflet (положите `leaflet/leaflet.js|css` рядом), читает `data.json` |

## Признаки отпечатка
- `spoof_sni` — SNI «больших» сайтов, которые режутся, если идут на чужой IP (защита от маскировки Reality);
- `rst_sni` — SNI, на которые приходит поддельный RST; `rst_sig` — его сигнатура относительно настоящего SYN-ACK: window, TOS, IP ID (zero/same/rand), TTL (srv = подогнан);
- `badsum_seen`, `md5_seen` — видит ли коробка пакеты с битой суммой или опцией TCP-MD5 (то есть сработает ли такой фейк);
- `reassembles` — ловит ли SNI в ClientHello, разрезанном на 40-байтные сегменты;
- `whitelist_mode` — режется всё, даже контрольный SNI.

`null` — не определить (нет триггера или контрольный поток не проходит).

## Поколения («прошивка по поведению»)
Номер прошивки ТСПУ снаружи не виден. Вместо него — хеш отпечатка. Если новый хеш держится `confirm_runs` прогонов подряд, поколение меняется: `ISP-A → ISP-B`. Это сигнал агенту перепроверить стратегии. История — `history.jsonl`.

## Выход
- `state_dir/latest.json` — по узлу: поколение, признаки и `hints` для агента (`fake_ttl_max`, `badsum_fake`, `md5sig_fake`, `split_helps`, `avoid_masquerade_sni`, `rst_blacklist`, `whitelist_mode`);
- `state_dir/history.jsonl`, `state_dir/state.json`;
- `map_dir/data.json` — у сайтов с тем же `id` обновляются `fp`, `history`, `features`. Положение коробки (`tspu.after_hop` и т.д.) меряется вручную по TTL (ниже) и в `data.json` вписывается руками.

## Установка
```sh
# приёмник (VPS): поменяйте IFACE в юните под свой интерфейс, откройте порты в фаерволе
install -D -m644 receiver/tspu_rx.py /usr/local/lib/tspu-rx/tspu_rx.py
install -m644 receiver/tspu-rx.service /etc/systemd/system/ && systemctl enable --now tspu-rx
# управляющий хост
install -D -m755 tspu_fp.py /usr/local/lib/tspu-map/tspu_fp.py
install -D -m644 probe/*.py -t /usr/local/lib/tspu-map/probe/
cp tspu-fp.example.json /etc/tspu-fp.json && chmod 600 /etc/tspu-fp.json   # свои узлы и приёмник
python3 -I /usr/local/lib/tspu-map/tspu_fp.py --dry                        # пробный прогон
install -m644 systemd/tspu-fp.* /etc/systemd/system/ && systemctl enable --now tspu-fp.timer
```
Узел в конфиге — команда, которая выполняет bash-скрипт: `"mode": "stdin"` (скрипт в stdin: `bash -s`, `ssh host bash -s`) или `"mode": "arg"` (скрипт последним аргументом).

## Положение коробки (вручную)
```sh
REPS=3 LATER=3 MODE=cont python3 -I probe/ttlprobe.py RECEIVER 47400 example.com,rutracker.org,junk,gap 1,2,3,4,5,6,8,10 > batch.json
```
Если ClientHello с запрещённым SNI и TTL=N убивает поток, а с TTL=N−1 нет, коробка стоит между хопами N−1 и N. Дошло ли продолжение, видно в логе приёмника по меткам `P<порт>-`.
