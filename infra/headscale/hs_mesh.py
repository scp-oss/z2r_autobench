"""Общие настройки сети Headscale: /etc/hs-mesh.json (пример — hs-mesh.example.json)."""
import json, re
CFG = json.load(open("/etc/hs-mesh.json"))
SERVER, PORT = CFG["server"], int(CFG.get("port", 51843))
STANDBY = CFG.get("standby", [])
def cf_email():
    d = CFG["dns"]
    if d.get("cf_email_file"):
        return open(d["cf_email_file"]).read().strip()
    # прежний источник: строка CLOUDFLARE_ACCOUNT_EMAIL=... в env-файле
    return re.search(r'^CLOUDFLARE_ACCOUNT_EMAIL=["\']?([^"\'\n]+)', open(d["cf_email_env"]).read(), re.M).group(1)
