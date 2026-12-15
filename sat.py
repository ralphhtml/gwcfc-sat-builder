#!/usr/bin/env python3
"""Draws the satellite pictures for the Guta Forecasting Center radar site and uploads them, signed.

    python3 sat.py --group east-meso --loop 320      # keep going for 320 minutes
    python3 sat.py --group east-conus --once --dry   # one pass, upload nothing

One job a group of sectors. A job goes round its sectors for a few hours: each time, any scan that has come out is
drawn, the new pictures are uploaded, and the server is told (a check-in) that this job is alive. The server keeps
the lists of frames; only pictures are sent. While the check-ins keep coming the server's own satellite jobs draw
nothing, and they start again by themselves if these stop.

The drawing code is pipeline.bin, encrypted: it is not readable from this repository. The server's address and the
signing key come from the environment (repository secrets) and are never printed.
"""
import argparse
import base64
import calendar
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PART_BYTES = 30 * 1024 * 1024

# group: (seconds between passes, [what to draw])
GROUPS = {
    # Four jobs, not nine: GitHub runs twenty jobs at a time for the whole account, and the models, the small jobs
    # and the archive builder need room too. The small sectors (a few seconds each) share one job and still come
    # round every minute; the big ones share by how long a pass takes.
    "boxes":    (60,  [("east", "meso1"), ("east", "meso2"), ("west", "meso1"), ("west", "meso2"),
                       ("himawari", "japan"), ("himawari", "target")]),
    "conus":    (120, [("east", "conus"), ("west", "conus")]),
    "fulldisk": (120, [("east", "fulldisk"), ("west", "fulldisk")]),
    "world":    (120, [("himawari", "fulldisk")]),
    # Global in a job of its own (Dec 12, 2026): behind the Himawari full disk in "world" it was never reached when
    # that build hung, and the Global satellite showed "Not built" for days. Alone it builds in about 80 seconds.
    "global":   (30, [("global", None)]),
    # Meteosat (EUMETView's pictures) in a job of its own (Dec 11, 2026): sharing the world job, its fifty-odd products
    # came round once in one to two hours. Passes run back to back, the most-wanted products first in each.
    "eumetsat": (60,  [("eumetsat", None)]),
    # The colour products' tile pictures (see build_tiles), a job of their own so neither waits on the other.
    "tiles":    (60, []),
    # Every other colour product as tiles too (Dec 13, 2026): Air Mass, Dust, Night Microphysics and the rest were left
    # to each browser, which read about 17 MB of NOAA's files a frame and took 20 to 30 seconds a loop. Two more jobs
    # of their own, so the daytime products above are not held up: the infrared mixes (cheap, 2 km) and the rest.
    "tilesir":  (60, []),
    "tilesday": (60, []),
    # The full disks packed whole for the page's graphics card (sat_scanpack in the site's code): GOES-East and West,
    # Himawari and GK2A, each band's newest scan as one small file, kept six hours on the server.
    "scans":    (60, []),
}
# The products each extra tiles job draws (read by sat_tiles.BUILD_PRODUCTS when it is first imported).
TILE_SETS = {
    "tilesir": "airmass,dust,firetemp,nightmicro,nightfog,microphysics24,ash,so2,splitwindow,tropicalairmass,wvirdiff,diffwv,simplewv,refl39,firediff,firehotspot",
    "tilesday": "daymicro,daymicrowinter,daycloudconvection,daycloudtype,daylandcloudfire,convstorms,falsecolor,overview,rocketplume,snow,blowingsnow",
}

# The builder keeps only the last couple of hours on its own disk: the server holds the archive.
os.environ.setdefault("GWCFC_SAT_KEEP_HOURS", "2")
os.environ.setdefault("GWCFC_NO_UPLOADS", "1")


def log(msg):
    print(time.strftime("%H:%M:%S", time.gmtime()), msg, flush=True)


def unlock_pipeline():
    """The drawing code, unpacked to a temporary folder and put on the import path. The key is derived from the
    signing key, so only a job here (or the owner) can unlock it."""
    plain = os.path.join(HERE, "pipeline")
    if os.path.isdir(plain):
        sys.path.insert(0, plain)
        return True
    key = os.environ.get("GWCFC_UPLOAD_KEY") or ""
    body = "".join(ln.strip() for ln in key.splitlines() if ln.strip() and not ln.startswith("-----"))
    if not body:
        return False
    env = dict(os.environ, GWCFC_BUNDLE_PASS=hashlib.sha256(body.encode()).hexdigest())
    out = tempfile.mkdtemp(prefix="pl-")
    dec = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-in",
                          os.path.join(HERE, "pipeline.bin"), "-pass", "env:GWCFC_BUNDLE_PASS"],
                         capture_output=True, env=env)
    if dec.returncode != 0:
        return False
    with tarfile.open(fileobj=io.BytesIO(dec.stdout), mode="r:gz") as tf:
        tf.extractall(out, filter="data")
    sys.path.insert(0, out)
    return True


def sign(msg, key_path):
    fd, mp = tempfile.mkstemp(prefix="m-")
    with os.fdopen(fd, "wb") as fh:
        fh.write(msg)
    try:
        return subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", key_path, "-rawin", "-in", mp],
                              capture_output=True, check=True).stdout
    finally:
        os.unlink(mp)


# Where the parsing server can be reached right now: the same public record the page reads (Firestore piEndpoint/models).
# The saved GWCFC_BASE secret pointed at an address that stopped answering, and every upload from Dec 9, 2026 on went
# nowhere (the full disks, the tiles and the scans alike). The record is read again every five minutes, so a server that
# moves mid-run is followed; the secret is used only when the record cannot be read. The address is never printed.
_LIVE = {"url": "", "at": 0.0}
LIVE_DOC = ("https://firestore.googleapis.com/v1/projects/gwcfc-radar/databases/(default)"
            "/documents/piEndpoint/models")


def live_base(fallback):
    import requests
    if time.time() - _LIVE["at"] < 300:
        return _LIVE["url"] or fallback
    _LIVE["at"] = time.time()
    try:
        r = requests.get(LIVE_DOC, timeout=15)
        url = (((r.json() or {}).get("fields") or {}).get("url") or {}).get("stringValue") if r.ok else ""
        _LIVE["url"] = url.strip().rstrip("/") if isinstance(url, str) and url.startswith("https://") else ""
    except Exception:                                   # noqa: BLE001
        _LIVE["url"] = ""
    return _LIVE["url"] or fallback


# Nothing goes to the parsing server with GWCFC_NO_SERVER=1 (Dec 15, 2026: Ralph, "nothing on the server, like at
# all"). The pictures and scans go to Hugging Face instead (hf_pic_upload, hf_send_scans); without HF_TOKEN a group
# then sends nothing at all rather than falling back to the server.
NO_SERVER = (os.environ.get("GWCFC_NO_SERVER") or "").strip() == "1"
# The satellites the scans job packs (comma list of sat_scanpack.SATS keys; empty means all), so two builders can each
# take their own satellites without writing over each other's index.
SCAN_SATS = [x.strip() for x in (os.environ.get("GWCFC_SCAN_SATS") or "").split(",") if x.strip()] or None


def post(base, key_path, run, kind, part, body, tries=5, region="satellite"):
    if NO_SERVER:
        raise RuntimeError("server uploads are off (GWCFC_NO_SERVER)")
    import requests
    last = ""
    base = live_base(base)
    for n in range(tries):
        sha = hashlib.sha256(body).hexdigest()
        ts = str(int(time.time()))
        msg = "\n".join(["gwcfc-upload-v1", "tree", region, run, kind, str(part), sha, ts]).encode()
        headers = {"X-GWCFC-Model": "tree", "X-GWCFC-Region": region, "X-GWCFC-Run": run, "X-GWCFC-Kind": kind,
                   "X-GWCFC-Part": str(part), "X-GWCFC-Sha256": sha, "X-GWCFC-Ts": ts,
                   "X-GWCFC-Sig": base64.b64encode(sign(msg, key_path)).decode(),
                   "Content-Type": "application/octet-stream", "User-Agent": "gwcfc-sat-builder"}
        try:
            r = requests.post(base + "/models/upload", data=body, headers=headers, timeout=300)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code} {r.text[:200]}"
            if r.status_code in (400, 403, 409, 413):
                break
        except Exception as e:                          # noqa: BLE001
            last = e.__class__.__name__                 # the address is in the message, so only the kind is kept
        time.sleep(min(40, 4 * 2 ** n))
    raise RuntimeError(f"upload of {kind} {part} failed: {last}")


def new_files(root, rel, sent):
    """{frame: [file names]} under one sector folder that have not been sent yet (whole files only)."""
    out = {}
    d = os.path.join(root, *rel.split("/"))
    try:
        frames = sorted(x for x in os.listdir(d) if x[:1].isdigit() and os.path.isdir(os.path.join(d, x)))
    except OSError:
        return out
    for fr in frames:
        for n in sorted(os.listdir(os.path.join(d, fr))):
            p = os.path.join(d, fr, n)
            if n.endswith(".part") or n.startswith("."):
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if size > 0 and sent.get(f"{rel}/{fr}/{n}") != size:
                out.setdefault(fr, []).append(n)
    return out


def frames_for(root, rel, stamps):
    """What the server is asked to list: the local manifest's entries for the frames just sent."""
    try:
        with open(os.path.join(root, *rel.split("/"), "manifest.json")) as fh:
            man = json.load(fh)
    except (OSError, ValueError):
        return None
    prods = {}
    for key, p in (man.get("products") or {}).items():
        rows = [f for f in (p.get("frames") or []) if f.get("t") in stamps]
        if rows:
            prods[key] = {"label": p.get("label"), "built": p.get("built"), "frames": rows}
    head = {k: v for k, v in man.items() if k not in ("products", "updated") and isinstance(v, (str, int, float))}
    return {"dir": rel, "head": head, "products": prods} if prods else None


# -- The pictures on Hugging Face (Dec 15, 2026) -------------------------------------------------------------------
# Off the parsing server too: with GWCFC_HF_PIC_REPO set (and HF_TOKEN), each pass's new pictures go to that dataset in
# the server's layout (satellite/<sat>/<sector>/<frame>/<product>.webp and the sector's manifest.json), one commit a
# pass. The server merged each upload's frames into the sector's manifest; here the builder does it, reading the
# manifest from the dataset first, and lets go of frames older than GWCFC_HF_PIC_KEEP_H hours (the page plays the last
# twelve) in the same commit. Without the setting nothing changes: the pictures go to the server as before.
HF_PIC_REPO = (os.environ.get("GWCFC_HF_PIC_REPO") or "").strip()
PIC_KEEP_H = float(os.environ.get("GWCFC_HF_PIC_KEEP_H") or 12)
_HF_PIC_API = {"api": None}


def hf_pic_on():
    return hf_on() and bool(HF_PIC_REPO)


def _stamp_epoch(t):
    for f in ("%Y%m%d_%H%M%S", "%Y%m%d_%H%M"):
        try:
            return calendar.timegm(time.strptime(str(t), f))
        except (ValueError, TypeError):
            continue
    return None


def _hf_pic_manifest(rel):
    import requests
    try:
        r = requests.get(f"https://huggingface.co/datasets/{HF_PIC_REPO}/resolve/main/satellite/{rel}/manifest.json",
                         params={"t": str(int(time.time()))}, timeout=30)
        if r.status_code == 200:
            man = r.json()
            if isinstance(man, dict) and isinstance(man.get("products"), dict):
                return man
    except Exception:                                   # noqa: BLE001
        pass
    return {"products": {}}


def hf_pic_upload(root, rel, names, spec):
    """One sector's new pictures, its merged manifest and the removal of its frames past PIC_KEEP_H: one commit."""
    from huggingface_hub import HfApi, CommitOperationAdd, CommitOperationDelete
    if _HF_PIC_API["api"] is None:
        _HF_PIC_API["api"] = HfApi(token=os.environ["HF_TOKEN"].strip())
    api = _HF_PIC_API["api"]
    sec = os.path.join(root, *rel.split("/"))
    man = _hf_pic_manifest(rel)
    for k, v in ((spec or {}).get("head") or {}).items():
        if k not in ("products", "updated") and k not in man and isinstance(v, (str, int, float)):
            man[k] = v
    for key, p in ((spec or {}).get("products") or {}).items():
        cur = man["products"].get(key) if isinstance(man["products"].get(key), dict) else {}
        frames = {fr["t"]: fr for fr in (cur.get("frames") or []) if isinstance(fr, dict) and "t" in fr}
        for fr in p.get("frames") or []:
            t = fr.get("t") if isinstance(fr, dict) else None
            if not isinstance(t, str):
                continue
            name = next((n for n in (f"{key}.webp", f"{key}.png") if os.path.isfile(os.path.join(sec, t, n))), None)
            if not name:
                continue
            frames[t] = {"t": t, "file": f"{t}/{name}", "bounds": fr.get("bounds")}
        cur = dict(cur, frames=sorted(frames.values(), key=lambda x: x["t"]))
        for f in ("label", "built"):
            if p.get(f) is not None:
                cur[f] = p[f]
        man["products"][key] = cur
    # Frames past the keep go: from the manifest, and their folders from the dataset (only folders a manifest listed,
    # so every removal names something that is there).
    cut = time.time() - PIC_KEEP_H * 3600
    listed_before, kept = set(), set()
    for p in man["products"].values():
        fr_all = p.get("frames") or []
        listed_before.update(fr["t"] for fr in fr_all)
        p["frames"] = [fr for fr in fr_all if (_stamp_epoch(fr["t"]) or 0) >= cut]
        kept.update(fr["t"] for fr in p["frames"])
    new_stamps = {fr for fr, _ in names}
    gone = sorted(t for t in listed_before - kept if t not in new_stamps)
    man["updated"] = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    ops = [CommitOperationDelete(path_in_repo=f"satellite/{rel}/{t}/", is_folder=True) for t in gone]
    ops += [CommitOperationAdd(path_in_repo=f"satellite/{rel}/{fr}/{n}", path_or_fileobj=os.path.join(sec, fr, n))
            for fr, n in names]
    ops.append(CommitOperationAdd(path_in_repo=f"satellite/{rel}/manifest.json",
                                  path_or_fileobj=json.dumps(man, separators=(",", ":")).encode()))
    for k in range(6):
        try:
            api.create_commit(HF_PIC_REPO, repo_type="dataset", operations=ops,
                              commit_message=f"satellite {rel}: {len(names)} files, {len(gone)} old frames removed")
            return len(gone)
        except Exception as e:                          # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", None)
            # A folder named for removal that is already gone (another run took it) fails the whole commit: try
            # again without the removals, which the next pass makes again.
            if code == 404 and any(isinstance(o, CommitOperationDelete) for o in ops):
                ops = [o for o in ops if not isinstance(o, CommitOperationDelete)]
                continue
            if k == 5 or code not in (408, 409, 412, 429, 500, 502, 503, 504, None):
                log(f"hf: satellite {rel} commit failed: {code} {str(e)[:160]}")
                raise RuntimeError(f"hf commit failed ({code or e.__class__.__name__})")
            time.sleep(min(60, 5 * 2 ** k))
    return 0


def upload(base, key_path, root, job, rels, sent, state, dry):
    """Send what is new under these sector folders, then check in. Returns how many files went."""
    run = time.strftime("%Y%m%d_%H", time.gmtime())
    total = 0
    if hf_pic_on() and not dry:
        for rel in rels:
            fresh = new_files(root, rel, sent)
            if not fresh:
                continue
            names = [(fr, n) for fr in sorted(fresh) for n in fresh[fr]]
            gone = hf_pic_upload(root, rel, names, frames_for(root, rel, set(fresh)))
            for fr, n in names:
                sent[f"{rel}/{fr}/{n}"] = os.path.getsize(os.path.join(root, *rel.split("/"), fr, n))
            total += len(names)
            log(f"  {rel}: {len(names)} files to Hugging Face, {gone} old frames removed")
        if len(sent) > 20000:
            for k in [k for k in sent if not os.path.exists(os.path.join(root, *k.split("/")))]:
                sent.pop(k, None)
        return total
    for rel in rels:
        fresh = new_files(root, rel, sent)
        if not fresh:
            continue
        names = [(fr, n) for fr in sorted(fresh) for n in fresh[fr]]
        if dry:
            log(f"  {rel}: {len(names)} new files in {len(fresh)} frames (not sent)")
            for fr, n in names:
                sent[f"{rel}/{fr}/{n}"] = os.path.getsize(os.path.join(root, *rel.split("/"), fr, n))
            continue
        batch, size, part = [], 0, 0

        def flush():
            nonlocal batch, size, part
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                for fr, n in batch:
                    tf.add(os.path.join(root, *rel.split("/"), fr, n), arcname=f"{rel}/{fr}/{n}", recursive=False)
            post(base, key_path, run, "part", part, buf.getvalue())
            part += 1
            batch, size = [], 0
        sizes = {}
        for fr, n in names:
            s = os.path.getsize(os.path.join(root, *rel.split("/"), fr, n))
            sizes[(fr, n)] = s
            if batch and size + s > PART_BYTES:
                flush()
            batch.append((fr, n))
            size += s
        if batch:
            flush()
        body = {"job": job}
        fr_spec = frames_for(root, rel, set(fresh))
        if fr_spec:
            body["frames"] = fr_spec
        got = post(base, key_path, run, "commit", part, json.dumps(body).encode())
        for (fr, n), s in sizes.items():
            sent[f"{rel}/{fr}/{n}"] = s
        total += len(names)
        state["checked_in"] = time.time()
        log(f"  {rel}: sent {len(names)} files, {sum(sizes.values()) / 1e6:.1f} MB; the server listed "
            f"{got.get('listed', 0)} new frames")
    # The check-in goes even with nothing new, every five minutes: it is what keeps the server's own job stood down
    # (the server waits half an hour before taking a sector back). Not more often: every request is work for the
    # server's web process, which answers the site too (2026-11-23: thirteen jobs checking in every minute beside
    # the model uploads, and the site's requests took 1 to 11 seconds).
    if not dry and time.time() - state.get("checked_in", 0) > 300:
        post(base, key_path, run, "commit", 0, json.dumps({"job": job}).encode())
        state["checked_in"] = time.time()
    # Forget files the local prune has let go of, so the note of what was sent does not grow for ever.
    if len(sent) > 20000:
        for k in [k for k in sent if not os.path.exists(os.path.join(root, *k.split("/")))]:
            sent.pop(k, None)
    return total


# -- The packed scans on Hugging Face (Dec 14, 2026) ---------------------------------------------------------------
# Off the parsing server, whose disk filled: the scans and their indexes go to the public dataset gwcfc/gwcfc-sat in
# the same layout (satscan/<sat>/index.json, satscan/<sat>/<frame>/...), one commit a pass, the frames older than six
# hours removed in that same commit, and the dataset's history squashed every few hours so removed files stop taking
# room. Only with the repository secret HF_TOKEN (a Hugging Face write token for the gwcfc organisation); without it
# the scans go to the server as before. The page reads whichever copy is fresh.
HF_SAT_REPO = os.environ.get("GWCFC_HF_SAT_REPO") or "gwcfc/gwcfc-sat"
SCAN_KEEP_H = 6
_HF = {"api": None, "ready": False, "squashed": 0.0}


def hf_on():
    return bool((os.environ.get("HF_TOKEN") or "").strip())


def hf_api():
    if _HF["api"] is None:
        from huggingface_hub import HfApi
        _HF["api"] = HfApi(token=os.environ["HF_TOKEN"].strip())
    if not _HF["ready"]:
        try:
            _HF["api"].create_repo(HF_SAT_REPO, repo_type="dataset", private=False, exist_ok=True)
        except Exception as e:                          # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", "?")
            log(f"hf: {HF_SAT_REPO} could not be made or checked ({e.__class__.__name__} {code})")
        _HF["ready"] = True
    return _HF["api"]


def hf_send_scans(root, names, log_label="satscan"):
    """One commit: the new scan files, each satellite's index last in the list, and the frames past SCAN_KEEP_H gone."""
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete
    api = hf_api()
    ops = [CommitOperationAdd(path_in_repo="satscan/" + arc, path_or_fileobj=p) for arc, p in names]
    cut = time.strftime("%Y%m%d_%H%M", time.gmtime(time.time() - SCAN_KEEP_H * 3600))
    gone = 0
    try:
        for e in api.list_repo_tree(HF_SAT_REPO, repo_type="dataset", path_in_repo="satscan", recursive=False):
            sat = e.path.split("/")[-1]
            for fr in api.list_repo_tree(HF_SAT_REPO, repo_type="dataset", path_in_repo=e.path, recursive=False):
                name = fr.path.split("/")[-1]
                if re.fullmatch(r"\d{8}_\d{4}", name) and name < cut and not any(a.startswith(f"{sat}/{name}/") for a, _ in names):
                    ops.insert(0, CommitOperationDelete(path_in_repo=fr.path + "/", is_folder=True))
                    gone += 1
    except Exception:                                   # noqa: BLE001  (an empty dataset has no satscan folder yet)
        pass
    for k in range(6):
        try:
            api.create_commit(HF_SAT_REPO, repo_type="dataset", operations=ops,
                              commit_message=f"{log_label}: {len(names)} files, {gone} old frames removed")
            break
        except Exception as e:                          # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", None)
            if k == 5 or code not in (408, 409, 412, 429, 500, 502, 503, 504, None):
                log(f"hf: commit to {HF_SAT_REPO} failed: {code} {str(e)[:160]}")
                raise RuntimeError(f"hf commit failed ({code or e.__class__.__name__})")
            time.sleep(min(60, 5 * 2 ** k))
    # Removed files stay in the history until it is squashed: every three hours, on a dataset of its own only (a shared
    # one, the models' gwcfc-models-4, is squashed by the model builder's own prune, and squashing it from here would
    # race the models' commits).
    if HF_SAT_REPO == "gwcfc/gwcfc-sat" and time.time() - _HF["squashed"] > 3 * 3600:
        _HF["squashed"] = time.time()
        try:
            api.super_squash_history(repo_id=HF_SAT_REPO, repo_type="dataset", commit_message="Squash history: old scans freed")
            log("hf: history squashed")
        except Exception as e:                          # noqa: BLE001
            log(f"hf: squash skipped ({e.__class__.__name__})")
    return gone


def send_scans(base, key_path, root, sent, dry):
    """The packed full disks not sent yet, with each satellite's index, into the server's satscan folder (frames
    there are named for their time, so the commit's keep_hours lets go of them after six hours)."""
    run = time.strftime("%Y%m%d_%H", time.gmtime())
    top = os.path.join(root, "satscan")
    names = []
    for sat in sorted(os.listdir(top)) if os.path.isdir(top) else []:
        d = os.path.join(top, sat)
        for fr in sorted(x for x in os.listdir(d) if x[:1].isdigit() and os.path.isdir(os.path.join(d, x))):
            for n in sorted(os.listdir(os.path.join(d, fr))):
                p = os.path.join(d, fr, n)
                if n.startswith(".") or n.endswith(".part"):
                    continue
                if sent.get(p) != os.path.getsize(p):
                    names.append((f"{sat}/{fr}/{n}", p))
    if not names:
        return 0
    # Each index goes last, so the page never lists a frame whose files are not there yet.
    for sat in sorted(os.listdir(top)):
        ip = os.path.join(top, sat, "index.json")
        if os.path.exists(ip):
            names.append((f"{sat}/index.json", ip))
    if dry:
        log(f"  satscan: {len(names)} files (not sent)")
        return len(names)
    if hf_on():
        gone = hf_send_scans(root, names)
        log(f"  satscan: {len(names)} files to Hugging Face, {gone} old frames removed")
        for arc, p in names:
            if not arc.endswith("index.json"):
                sent[p] = os.path.getsize(p)
        return len(names)
    batch, size, part = [], 0, 0

    def flush():
        nonlocal batch, size, part
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for arc, p in batch:
                tf.add(p, arcname=arc, recursive=False)
        post(base, key_path, run, "part", part, buf.getvalue(), region="satscan")
        part += 1
        batch, size = [], 0
    for arc, p in names:
        s = os.path.getsize(p)
        if batch and size + s > PART_BYTES:
            flush()
        batch.append((arc, p))
        size += s
    if batch:
        flush()
    post(base, key_path, run, "commit", part, json.dumps({"job": "sat-scan", "keep_hours": 6}).encode(), region="satscan")
    for arc, p in names:
        if not arc.endswith("index.json"):
            sent[p] = os.path.getsize(p)
    return len(names)


def build_tiles(base, key_path, root, done, dry, per_pass=4):
    """Satellite tiles (Dec 10, 2026): the colour products a phone cannot draw sharp itself, drawn here once per scan
    for the whole sector at the scan's own detail and uploaded (tiles/base under the satellite folder). The server
    cuts the map tiles from them (sat_tiles.py); this is the heavy part, kept off the server. Newest scans first, a
    few a pass, so a new scan is out within a pass or two and the loop's older scans fill in behind it."""
    try:
        import sat_tiles as T
        import sat_products as SPR
    except Exception as e:                              # noqa: BLE001  (an older pipeline.bin without the tile code)
        log(f"tiles: not in this pipeline ({e.__class__.__name__})")
        return 0
    out = os.path.join(root, "tiles", "base")
    now_ms = int(time.time() * 1000)
    todo = []
    # (sat_post, not post: the loop variable must not hide post(), the upload, as it did on Dec 10, 2026, when
    # every upload failed with "'str' object is not callable" and the server drew every scan itself.)
    for sat_post, sector in T.BUILD_SECTORS:
        for pid in T.BUILD_PRODUCTS:
            try:
                got = SPR.frames(sat_post, pid, sector, now_ms, 12)
            except Exception:                           # noqa: BLE001
                got = None
            for f in reversed((got or {}).get("frames") or []):
                k = (got["bucket"], f["key"], pid, sector)
                if k not in done:
                    todo.append((f.get("t") or 0, k))
    todo.sort(key=lambda x: -x[0])
    n = 0
    for _t, (bucket, key, pid, sector) in todo[:per_pass]:
        try:
            rgba, geo = T.draw(bucket, key, pid, sector)
            files = T.write_upload(rgba, geo, out_dir=out)
            del rgba
            if not dry:
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tf:
                    for fp in files:
                        tf.add(fp, arcname="tiles/base/" + os.path.basename(fp), recursive=False)
                run = time.strftime("%Y%m%d_%H", time.gmtime())
                post(base, key_path, run, "part", 0, buf.getvalue())
                post(base, key_path, run, "commit", 1, json.dumps({"job": "sat-tiles"}).encode())
            for fp in files:
                try:
                    os.remove(fp)
                except OSError:
                    pass
            done.add((bucket, key, pid, sector))
            n += 1
        except Exception as e:                          # noqa: BLE001
            log(f"tiles {pid}/{sector}: {e.__class__.__name__}: {str(e)[:120] if 'http' not in str(e).lower() else ''}")
            done.add((bucket, key, pid, sector))        # not tried again every pass
    if len(done) > 4000:
        done.clear()
    return n


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", required=True, choices=sorted(GROUPS))
    ap.add_argument("--loop", type=int, default=0, help="minutes to keep going")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry", action="store_true", help="draw, do not upload")
    a = ap.parse_args(argv)
    base = (os.environ.get("GWCFC_BASE") or "").strip().rstrip("/")
    key = os.environ.get("GWCFC_UPLOAD_KEY") or ""
    if not a.dry and (not base or "PRIVATE KEY" not in key):
        print("::warning::Nothing drawn: add the repository secrets GWCFC_BASE and GWCFC_UPLOAD_KEY "
              "(Settings > Secrets and variables > Actions).", flush=True)
        return 0          # not a failure: the run's page shows the note
    if not unlock_pipeline():
        print("::warning::Nothing drawn: the code could not be unlocked (is GWCFC_UPLOAD_KEY the right key?)", flush=True)
        return 0          # not a failure: the run's page shows the note
    key_path = None
    if not a.dry:
        fd, key_path = tempfile.mkstemp(prefix="k-")
        with os.fdopen(fd, "w") as fh:
            fh.write(key.strip() + "\n")
        os.chmod(key_path, 0o600)

    import satellite_pipeline as SP
    import sat_engine as SE
    period, items = GROUPS[a.group]
    root = SP.OUT_DIR
    os.makedirs(root, exist_ok=True)
    eng = SE.Engine()
    if a.group in TILE_SETS:
        os.environ["GWCFC_SAT_TILE_PRODUCTS"] = TILE_SETS[a.group]
    E = None
    sent = {x: {} for x in range(len(items))}
    state = {x: {} for x in range(len(items))}
    end = time.time() + a.loop * 60
    n_pass = 0
    tiles_done = set()
    scans_done, scans_sent = set(), {}
    scans_warned = [0, 0, 0]
    while True:
        t0 = time.time()
        # The scans job packs the full disks whole for the page's graphics card (see send_scans).
        if a.group == "scans":
            try:
                import sat_scanpack as SS
                # Once a run: the server's own index, so the index sent from this fresh machine keeps the older frames
                # the server still holds (an older pipeline.bin has no seed_published and is passed over).
                if not scans_warned[2] and hasattr(SS, "seed_published"):
                    scans_warned[2] = 1
                    try:
                        if hf_on() or not NO_SERVER:
                            SS.seed_published(root, (f"https://huggingface.co/datasets/{HF_SAT_REPO}/resolve/main" if hf_on() else live_base(base)))
                    except Exception:                    # noqa: BLE001
                        pass
                if NO_SERVER and not hf_on():
                    raise RuntimeError("no HF_TOKEN and server uploads are off: nothing to send to")
                n = SS.run_pass(root, sats=SCAN_SATS, done=scans_done)
                sent_n = send_scans(base, key_path, root, scans_sent, a.dry)
                if n or sent_n:
                    log(f"scans: packed {n}, sent {sent_n} files")
                if sent_n and not scans_warned[1]:
                    scans_warned[1] = 1
                    print(f"::notice title=scans::first upload went through ({sent_n} files)", flush=True)
            except Exception as e:                      # noqa: BLE001
                log(f"scans: {e.__class__.__name__}")
                # Shown on the run's page (the rest of the log is sealed): the kind of failure and any HTTP status,
                # never an address.
                m = re.search(r"HTTP \d{3}[^:]{0,80}", str(e))
                if time.time() - scans_warned[0] > 600:
                    scans_warned[0] = time.time()
                    print(f"::warning title=scans::{e.__class__.__name__} {m.group(0) if m else ''}".strip(), flush=True)
        # The tiles job draws the colour products' tile pictures (see build_tiles).
        if a.group in ("tiles", "tilesir", "tilesday") and not NO_SERVER:
            try:
                nt = build_tiles(base, key_path, root, tiles_done, a.dry, per_pass=8)
                if nt:
                    log(f"tiles: drew and sent {nt}")
            except Exception as e:                      # noqa: BLE001
                log(f"tiles: {e.__class__.__name__}")
        for i, (sat_key, sector) in enumerate(items):
            try:
                if sat_key == "global":
                    built = SP.build_global()
                    job, rels = "sat-global", [f"global/{sk}" for sk in SP.GLOBAL_SECTORS]
                elif sat_key == "eumetsat":
                    if E is None:
                        import eumetsat_pipeline as E_
                        E = E_
                    built = E.run_pass(list(E.SATS))
                    job, rels = "sat-eumetsat", [f"eumetsat/{sk}" for sk in E.SATS]
                else:
                    built = eng.build_sector(sat_key, sector)
                    job, rels = f"sat-{sat_key}-{sector}", [f"{sat_key}/{sector}"]
                n = upload(base, key_path, root, job, rels, sent[i], state[i], a.dry)
                if built or n:
                    log(f"{job}: drew {built}, sent {n} files")
            except Exception as e:                      # noqa: BLE001
                log(f"{sat_key}/{sector}: {e.__class__.__name__}: {str(e)[:160] if 'http' not in str(e).lower() else ''}")
        n_pass += 1
        if a.once or time.time() + period > end:
            break
        time.sleep(max(2, period - (time.time() - t0)))
    log(f"{a.group}: {n_pass} passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
