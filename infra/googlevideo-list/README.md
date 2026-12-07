# Список адресов googlevideo для zator

zator 1.5.5 обновляет общий список IP googlevideo только при старте слушателя. Этот скрипт раз в 6 часов
(`z2r-googlevideo-list.cron` → `/etc/cron.d/z2r-googlevideo-list`) перечитывает список средствами самого zator
(`z2r_lib/googlevideo_ips.sh`) и заливает в nft-набор `z2r_googlevideo4`.
```
install -m755 z2r-googlevideo-list-update.sh /usr/local/sbin/; install -m644 z2r-googlevideo-list.cron /etc/cron.d/z2r-googlevideo-list
```
