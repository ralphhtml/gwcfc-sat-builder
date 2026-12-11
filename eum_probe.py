"""One-off probe of EUMETSAT Data Store collections (Dec 10, 2026).

For each collection: may this account download its newest product now, only an hour later, or not at all; what files a
product holds; and, for the map layers to come, the variables inside one of its netCDF files (names, shapes, units).
Written to eum-probe.json (no key, no address), kept as the run's artifact.
"""
import datetime as dt
import json
import os
import sys
import tempfile
import time

import eumdac


def access(prod, name):
    try:
        with prod.open(entry=name) as src:
            src.read(4096)
        return True, ""
    except Exception as e:                              # noqa: BLE001
        xi = getattr(e, "extra_info", None) or {}
        return False, f"{e.__class__.__name__} {xi.get('status', '')} {str(e)[-80:]}"


def nc_vars(path):
    import netCDF4
    out = []
    with netCDF4.Dataset(path) as ds:
        def walk(g, pre):
            for k, v in g.variables.items():
                if len(out) > 120:
                    return
                out.append({"v": pre + k, "dims": list(v.dimensions), "shape": list(v.shape), "dtype": str(v.dtype),
                            "units": str(getattr(v, "units", ""))[:30], "long": str(getattr(v, "long_name", ""))[:70]})
            for k, sg in g.groups.items():
                walk(sg, pre + k + "/")
        walk(ds, "")
        attrs = {k: str(getattr(ds, k))[:80] for k in list(ds.ncattrs())[:25]}
    return out, attrs


def main():
    # EUMETSAT's new sign-in (Dec 11, 2026), the account's username and password, when set up; the old key otherwise.
    if os.environ.get("EUMDAC_USER", "").strip() and os.environ.get("EUMDAC_PW", ""):
        from eumdac.auth import Creds
        from eumdac.token import OAuth2Token
        tok = OAuth2Token().set_credentials(Creds(os.environ["EUMDAC_USER"].strip(), os.environ["EUMDAC_PW"]))
    else:
        tok = eumdac.AccessToken((os.environ["EUMETSAT_CONSUMER_KEY"].strip(), os.environ["EUMETSAT_CONSUMER_SECRET"].strip()))
    store = eumdac.DataStore(tok)
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    res = {}
    for tier, fn in (("1", "eum_probe_tier1.txt"), ("2", "eum_probe_tier2.txt")):
        for cid in open(fn).read().split():
            r = {"tier": tier}
            t0 = time.time()
            try:
                coll = store.get_collection(cid)
                prods = list(coll.search(dtstart=now - dt.timedelta(days=3), dtend=now))
                prods.sort(key=lambda p: p.sensing_start, reverse=True)
                if not prods:
                    r["access"] = "no products in 3 days"
                    res[cid] = r
                    continue
                p = prods[0]
                names = [str(e) for e in p.entries]
                r["newest"] = p.sensing_start.isoformat()
                r["product"] = str(p)[:140]
                r["n_files"] = len(names)
                r["files"] = names[:12]
                r["size_kb"] = getattr(p, "size", None)
                test = next((n for n in names if n.lower().endswith((".nc", ".grb", ".grib", ".grb2", ".bufr", ".bin", ".nat", ".h5", ".tif"))), names[0] if names else None)
                ok, why = access(p, test) if test else (False, "no files")
                r["fresh"] = ok
                if not ok:
                    r["fresh_why"] = why
                    old = [q for q in prods if (now - q.sensing_start).total_seconds() > 3900]
                    if old:
                        q = old[0]
                        qn = [str(e) for e in q.entries]
                        qt = next((n for n in qn if n.lower().endswith((".nc", ".grb", ".grb2", ".bufr", ".nat", ".h5", ".tif"))), qn[0] if qn else None)
                        ok2, why2 = access(q, qt) if qt else (False, "no files")
                        r["hour_old"] = ok2
                        if not ok2:
                            r["hour_old_why"] = why2
                        if ok2:
                            p, names = q, qn
                r["access"] = "live" if r.get("fresh") else "hour-old" if r.get("hour_old") else "refused"
                # The variables of one netCDF file, for the layers to come (tier 1, files of reasonable size).
                if tier == "1" and r["access"] != "refused":
                    ncs = [n for n in names if n.lower().endswith(".nc") and "TRAIL" not in n]
                    sz = float(r.get("size_kb") or 0)
                    if ncs and (sz / max(1, len(names))) < 250000:
                        pick = ncs[len(ncs) // 2]
                        d = tempfile.mkdtemp()
                        fp = os.path.join(d, "x.nc")
                        with p.open(entry=pick) as src, open(fp, "wb") as fh:
                            while True:
                                b = src.read(1 << 20)
                                if not b:
                                    break
                                fh.write(b)
                        r["nc_file"] = pick
                        r["nc_vars"], r["nc_attrs"] = nc_vars(fp)
                        os.remove(fp)
            except Exception as e:                      # noqa: BLE001
                r["error"] = f"{e.__class__.__name__}: {str(e)[:160]}"
            r["secs"] = round(time.time() - t0, 1)
            res[cid] = r
            print(cid, r.get("access"), r.get("error", ""), r["secs"], flush=True)
            json.dump(res, open("eum-probe.json", "w"), indent=1, default=str)


if __name__ == "__main__":
    sys.exit(main())
