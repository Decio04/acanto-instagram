"""Acanto Restauri – pubblicazione automatica su Instagram e Facebook da GitHub Actions.

Gira da solo ogni 15 minuti sui server di GitHub (anche a computer spento).
Ogni giro pubblica al massimo UN post: il primo «subito» non ancora uscito oppure il primo
arrivato alla sua data (due post con data mai a meno di 2 ore). Lo stato sta in stato.json,
che il workflow salva nell'archivio dopo ogni giro. I token arrivano dai segreti di GitHub
e non vengono mai stampati.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("META_API") or "https://graph.facebook.com/v24.0"
TOKEN = os.environ.get("META_TOKEN", "")
IG = os.environ.get("INSTAGRAM_USER_ID", "")
PAGINA = os.environ.get("FACEBOOK_PAGE_ID", "")
NTFY = os.environ.get("NTFY_TOPIC", "")
STATO = "stato.json"
ORE_TRA_POST_DATATI = 2
MAX_ERRORI = 3
ATTESA_MAX_S = 600


class Limite(Exception):
    pass


class Errore(Exception):
    pass


def meta(metodo, percorso, params=None):
    p = dict(params or {})
    p.setdefault("access_token", TOKEN)
    dati = urllib.parse.urlencode(p).encode()
    url = f"{API}/{percorso}"
    if metodo in ("GET", "DELETE"):
        url, dati = f"{url}?{dati.decode()}", None
    req = urllib.request.Request(url, data=dati, method=metodo)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        corpo = e.read().decode(errors="replace")
        try:
            err = json.loads(corpo).get("error", {})
        except Exception:  # noqa: BLE001
            err = {"message": corpo[:200]}
        if err.get("code") in (4, 17, 32, 613) or "request limit" in str(err.get("message", "")).lower():
            raise Limite(f"limite di richieste di Meta (code {err.get('code')})") from None
        raise Errore(f"Errore di Meta ({e.code}): {err.get('message')} [code {err.get('code')}]") from None


def avvisa(titolo, messaggio, link=None):
    if not NTFY:
        return
    corpo = {"topic": NTFY, "title": titolo, "message": messaggio, "tags": ["classical_building"]}
    if link:
        corpo["click"] = link
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(corpo).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20)
    except Exception:  # noqa: BLE001
        pass  # la notifica non deve mai fermare la pubblicazione


def leggi(percorso, vuoto):
    if os.path.exists(percorso):
        with open(percorso, encoding="utf-8") as f:
            return json.load(f)
    return vuoto


def scrivi_stato(st):
    with open(STATO + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(STATO + ".tmp", STATO)


def aspetta(contenitore):
    inizio = time.time()
    while time.time() - inizio < ATTESA_MAX_S:
        s = meta("GET", contenitore, {"fields": "status_code"}).get("status_code")
        if s == "FINISHED":
            return
        if s not in ("IN_PROGRESS", None):
            raise Errore(f"Instagram ha rifiutato il contenuto ({s}).")
        time.sleep(15)
    raise Errore("Instagram non ha finito l'elaborazione in 10 minuti.")


def titolo(p):
    return (p.get("didascalia") or "").split("\n")[0].strip() or p["id"]


def pubblica(p, s, salva):
    # 1. mai doppioni: se un post con la stessa didascalia è già su Instagram lo si adotta
    if not s.get("pubblicato"):
        ultimi = meta("GET", f"{IG}/media", {"fields": "caption,permalink,timestamp", "limit": "40"})
        gia = next((m for m in ultimi.get("data", []) if (m.get("caption") or "").strip() == p["didascalia"].strip()), None)
        if gia:
            s["pubblicato"] = {"quando": gia["timestamp"], "instagram_id": gia["id"], "instagram_link": gia.get("permalink")}
            s["nota"] = "già su Instagram: completato solo Facebook"
            salva()
        elif p["tipo"] == "solo_facebook":
            raise Errore("Post da completare solo su Facebook, ma non lo trovo su Instagram.")

    # 2. Instagram
    if not s.get("pubblicato"):
        if p["tipo"] == "reel":
            params = {"media_type": "REELS", "video_url": p["video"], "caption": p["didascalia"], "share_to_feed": "true"}
            if p.get("copertina_ms") is not None:
                params["thumb_offset"] = str(p["copertina_ms"])
            contenitore = meta("POST", f"{IG}/media", params)["id"]
        elif len(p["foto"]) == 1:
            contenitore = meta("POST", f"{IG}/media", {"image_url": p["foto"][0], "caption": p["didascalia"]})["id"]
        else:
            figli = [meta("POST", f"{IG}/media", {"image_url": u, "is_carousel_item": "true"})["id"] for u in p["foto"]]
            for f in figli:
                aspetta(f)
            contenitore = meta("POST", f"{IG}/media", {"media_type": "CAROUSEL", "children": ",".join(figli),
                                                        "caption": p["didascalia"]})["id"]
        aspetta(contenitore)
        r = meta("POST", f"{IG}/media_publish", {"creation_id": contenitore})
        s["pubblicato"] = {"quando": datetime.now(timezone.utc).isoformat(timespec="seconds"), "instagram_id": r["id"]}
        salva()  # Instagram è uscito: da qui non si torna mai indietro
        try:
            s["pubblicato"]["instagram_link"] = meta("GET", r["id"], {"fields": "permalink"}).get("permalink")
            salva()
        except Errore:
            pass

    # 3. Facebook
    if not s["pubblicato"].get("facebook_id"):
        tp = meta("GET", PAGINA, {"fields": "access_token"})["access_token"]
        if p["tipo"] == "reel":
            r = meta("POST", f"{PAGINA}/videos", {"file_url": p["video"], "description": p["didascalia"], "access_token": tp})
        else:
            params = {"message": p["didascalia"], "access_token": tp}
            for i, u in enumerate(p["foto"]):
                fid = meta("POST", f"{PAGINA}/photos", {"url": u, "published": "false", "access_token": tp})["id"]
                params[f"attached_media[{i}]"] = json.dumps({"media_fbid": fid})
            r = meta("POST", f"{PAGINA}/feed", params)
        s["pubblicato"]["facebook_id"] = r.get("id")
        s["pubblicato"]["facebook_link"] = f"https://www.facebook.com/{r.get('id')}"
        salva()


def main():
    if not (TOKEN and IG and PAGINA):
        print("Mancano i segreti META_TOKEN / INSTAGRAM_USER_ID / FACEBOOK_PAGE_ID.")
        return 1
    dati = leggi("dati.json", {"post": []})
    st = leggi(STATO, {"post": {}, "avvisi": {}, "ultimo_datato": 0, "giri": []})
    for k, v in (dati.get("gia_pubblicati") or {}).items():
        if not (st["post"].get(k) or {}).get("fatto"):
            st["post"][k] = {**(st["post"].get(k) or {}), "pubblicato": v, "fatto": True}

    adesso = datetime.now(ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d %H:%M")

    def registra(msg):
        print(f"{adesso}  {msg}")
        st["giri"] = [f"{adesso}  {msg}"] + st.get("giri", [])[:79]

    salva = lambda: scrivi_stato(st)  # noqa: E731

    attivi = [p for p in dati["post"] if not (st["post"].get(p["id"]) or {}).get("fatto")
              and not (st["post"].get(p["id"]) or {}).get("bloccato")]
    p = next((x for x in attivi if (st["post"].get(x["id"]) or {}).get("pubblicato")), None)  # Facebook rimasto a metà
    if not p:
        for x in attivi:
            if x["tipo"] == "reel" and not x.get("approvato"):
                continue
            if x["quando"] == "subito" or x["tipo"] == "reel" and x["quando"] <= adesso:
                p = x
                break
            if x["quando"] <= adesso and time.time() - st.get("ultimo_datato", 0) >= ORE_TRA_POST_DATATI * 3600:
                p = x
                break
    if not p:
        print(f"{adesso}  niente da pubblicare")
        salva()
        return 0

    s = st["post"].setdefault(p["id"], {})
    try:
        pubblica(p, s, salva)
        s["fatto"] = True
        s["errori"] = 0
        if p["quando"] != "subito" and p["tipo"] != "reel":
            st["ultimo_datato"] = time.time()
        registra(f"PUBBLICATO {p['id']}")
        salva()
        pub = s["pubblicato"]
        avvisa(f"Pubblicato: {titolo(p)}",
               f"Instagram: {pub.get('instagram_link') or '(link in arrivo)'}\nFacebook: {pub.get('facebook_link')}"
               + (f"\n({s['nota']})" if s.get("nota") else ""),
               pub.get("instagram_link") or pub.get("facebook_link"))
    except Limite as e:
        registra(f"{p['id']}: {e}, riprovo al prossimo giro")
        if time.time() - st["avvisi"].get("limite", 0) > 6 * 3600:
            st["avvisi"]["limite"] = time.time()
            avvisa("Pubblicazione in pausa", f"Meta ha chiesto di rallentare. «{titolo(p)}» riprende da solo.")
        salva()
    except Errore as e:
        s["errori"] = s.get("errori", 0) + 1
        s["ultimo_errore"] = str(e)
        registra(f"{p['id']}: ERRORE {s['errori']}/{MAX_ERRORI}: {e}")
        if s["errori"] >= MAX_ERRORI:
            s["bloccato"] = True
            ig = f"\nSu Instagram è già uscito: {s['pubblicato'].get('instagram_link')}" if s.get("pubblicato") else ""
            avvisa(f"Fermo: {titolo(p)}", f"{e}{ig}\nDillo a Claude: il resto del calendario va avanti.")
        salva()
    return 0


if __name__ == "__main__":
    sys.exit(main())
