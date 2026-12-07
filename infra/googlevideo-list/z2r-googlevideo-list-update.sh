#!/bin/bash
# Обновляет общий список IP googlevideo (zator) и заливает его в nft-набор z2r_googlevideo4.
# В zator 1.5.5 список тянется только при старте слушателя -> обновляем раз в 6 часов сами.
cd /opt/zator || exit 1
. z2r_lib/config.sh
. z2r_lib/googlevideo_ips.sh
googlevideo_ips_update force
