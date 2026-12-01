#!/usr/bin/env python3
"""
Pubblicatore cloud (gira su GitHub Actions ogni 30 minuti, anche a Mac spento).

Legge coda.json dal repo, pubblica AL MASSIMO un Reel la cui ora (due_at) è
passata, aggiorna coda.json e cancella il video dal repo dopo l'uscita.

Ordine sicuro anti-duplicati:
  1. crea il container Instagram e SALVA subito il suo id in coda.json;
  2. aspetta che Instagram finisca di elaborare il video (FINISHED);
  3. media_publish → status "published".
Se un run muore a metà, il run dopo riprende dal container salvato: se
Instagram lo segna già PUBLISHED non lo ripubblica.

Solo libreria standard (niente pip install sul runner).
Env: IG_TOKEN, IG_USER_ID, GH_TOKEN, GITHUB_REPOSITORY.
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

GRAPH = "https://graph.instagram.com/v21.0"
GH_API = "https://api.github.com"
CODA = "coda.json"
MAX_ATTEMPTS = 3
POLL_EVERY = 15  # secondi
POLL_MAX = 600  # 10 minuti, poi riprova al run successivo
TOKEN_MAX_AGE_DAYS = 50  # il token IG dura 60 giorni

IG_TOKEN = os.environ["IG_TOKEN"]
IG_USER = os.environ["IG_USER_ID"]
GH_TOKEN = os.environ["GH_TOKEN"]
REPO = os.environ["GITHUB_REPOSITORY"]


def _http(method, url, data=None, headers=None):
    body = None
    if data is not None:
        if headers and "json" in headers.get("Content-Type", ""):
            body = json.dumps(data).encode()
        else:
            body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")[:300]}


def ig(method, path, **params):
    params["access_token"] = IG_TOKEN
    if method == "GET":
        return _http("GET", f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}")
    return _http("POST", f"{GRAPH}/{path}", data=params)


def gh(method, path, payload=None):
    headers = {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    return _http(method, f"{GH_API}/repos/{REPO}/{path}", data=payload, headers=headers)


def load_coda():
    code, r = gh("GET", f"contents/{CODA}")
    if code != 200:
        sys.exit(f"❌ coda.json non leggibile ({code}): {r}")
    return json.loads(base64.b64decode(r["content"])), r["sha"]


def save_coda(coda, sha, msg):
    content = base64.b64encode(
        json.dumps(coda, indent=1, ensure_ascii=False).encode()
    ).decode()
    code, r = gh("PUT", f"contents/{CODA}", {"message": msg, "content": content, "sha": sha})
    if code not in (200, 201):
        sys.exit(f"❌ salvataggio coda.json fallito ({code}): {r}")
    return r["content"]["sha"]


def delete_clip(item):
    path = item.get("path")
    if not path:
        return
    code, r = gh("GET", f"contents/{urllib.parse.quote(path)}")
    if code != 200:
        return
    gh("DELETE", f"contents/{urllib.parse.quote(path)}",
       {"message": f"pubblicato, rimuovo {path}", "sha": r["sha"]})


def now_utc():
    return datetime.now(timezone.utc)


def check_token(coda):
    set_at = coda.get("meta", {}).get("token_set_at")
    if set_at:
        age = (now_utc() - datetime.fromisoformat(set_at)).days
        if age >= TOKEN_MAX_AGE_DAYS:
            sys.exit(f"❌ Token Instagram vecchio di {age} giorni: rinnovalo dal Mac "
                     f"(python3 pipeline.py cloud-token).")
    code, r = ig("GET", "me", fields="user_id,username")
    if code != 200:
        sys.exit(f"❌ Token Instagram non valido: {r.get('error', r)}")


def fail(item, msg):
    item["attempts"] = item.get("attempts", 0) + 1
    item["error"] = str(msg)[:300]
    item["container_id"] = None
    item["status"] = "failed" if item["attempts"] >= MAX_ATTEMPTS else "queued"
    print(f"⚠️  {item['id']}: {msg} (tentativo {item['attempts']}/{MAX_ATTEMPTS})")


def wait_container(cid):
    """Ritorna lo status_code finale (FINISHED/PUBLISHED/ERROR/EXPIRED) o IN_PROGRESS."""
    deadline = time.time() + POLL_MAX
    while True:
        code, r = ig("GET", cid, fields="status_code,status")
        status = r.get("status_code", "ERROR") if code == 200 else "ERROR"
        if status != "IN_PROGRESS" or time.time() > deadline:
            if status == "ERROR":
                print(f"   dettaglio errore: {r}")
            return status
        time.sleep(POLL_EVERY)


def publish(item):
    code, r = ig("POST", f"{IG_USER}/media_publish", creation_id=item["container_id"])
    if code == 200 and r.get("id"):
        item["status"] = "published"
        item["media_id"] = r["id"]
        item["published_at"] = now_utc().isoformat(timespec="seconds")
        item["error"] = None
        print(f"✅ Pubblicato {item['id']} → media {r['id']}")
        return True
    fail(item, r.get("error", r))
    return False


def main():
    coda, sha = load_coda()
    items = coda.get("items", [])

    # 1) riprendi un container lasciato a metà da un run precedente
    item = next((i for i in items if i["status"] == "container"), None)

    # 2) altrimenti il primo in coda già scaduto
    if item is None:
        due = [i for i in items if i["status"] == "queued"
               and datetime.fromisoformat(i["due_at"]) <= now_utc()]
        if not due:
            left = sum(i["status"] == "queued" for i in items)
            print(f"ℹ️  Niente da pubblicare ora ({left} in coda).")
            return
        item = min(due, key=lambda i: datetime.fromisoformat(i["due_at"]))

    check_token(coda)
    print(f"▶️  {item['id']} (previsto {item['due_at']})")

    if item["status"] == "queued":
        code, r = ig("POST", f"{IG_USER}/media", media_type="REELS",
                     video_url=item["url"], caption=item.get("caption", ""),
                     share_to_feed="true")
        if code != 200 or not r.get("id"):
            fail(item, r.get("error", r))
            save_coda(coda, sha, f"errore container {item['id']}")
            return
        item["status"] = "container"
        item["container_id"] = r["id"]
        sha = save_coda(coda, sha, f"container {item['id']}")

    status = wait_container(item["container_id"])
    if status == "IN_PROGRESS":
        print("⏳ Instagram sta ancora elaborando: riprovo al prossimo run.")
        return
    if status == "PUBLISHED":
        item["status"] = "published"
        item["published_at"] = now_utc().isoformat(timespec="seconds")
        print(f"✅ {item['id']} era già pubblicato.")
    elif status == "FINISHED":
        publish(item)
    else:
        fail(item, f"container {status}")

    save_coda(coda, sha, f"{item['status']} {item['id']}")
    if item["status"] == "published":
        delete_clip(item)
    if item["status"] == "failed":
        sys.exit(f"❌ {item['id']} fallito {MAX_ATTEMPTS} volte: {item['error']}")


if __name__ == "__main__":
    main()
