#!/usr/bin/env python3
"""Download model weights at session start from upstream sources at pinned identifiers (plan decision 6).

Weights live on the container disk (wiped with the pod; re-downloaded each COLD session — R3 measures the cost).
Uses the upstream tools so file layout matches what Remiqora expects:
  * audio.cpp:  python3 tools/model_manager_v2.py install <pkg>        (YuE2 q8 + VAE, SheetSage2, MuScriptor)
  * ACE-Step:   uv run --with hf_xet acestep-download --model <name>    (Turbo; Base in Phase 2)
  * remiqora-part: requested from the running app (request_parts) — Remiqora downloads it in the background
    (YuE2 + SheetSage2 + MuScriptor since 2026-12-04, so a slow download never keeps the studio closed)
    (ACE-Step Base for the editor's "Add a part")
After download, sizes and sha256 are recorded to /workspace/.rmq/models.observed.json for models.lock.json.
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

AUDIOCPP = "/opt/remiqora/external/audio.cpp"
ACE = "/opt/remiqora/external/ACE-Step-1.5"


def _run(argv, cwd, timeout=3600):
    t0 = time.time()
    p = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("%s failed: %s" % (argv[:4], p.stderr.decode(errors="replace")[-300:]))
    return round(time.time() - t0, 1)


def _du(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            if not os.path.islink(fp):
                total += os.path.getsize(fp)
    return total


def ensure(lock_path):
    lock = json.load(open(lock_path))
    observed = {"at": common.now_iso(), "models": []}
    for m in lock["models"]:
        if not m.get("enabled", True):
            continue
        if m["installer"] == "audiocpp":
            secs = _run([sys.executable, "tools/model_manager_v2.py", "install", m["package"]], AUDIOCPP)
            path = os.path.join(AUDIOCPP, "models")
        elif m["installer"] == "acestep":
            # Non-fatal: upstream ACE-Step downloads its checkpoints by itself on first generation (setup_linux.sh:381).
            try:
                secs = _run(["uv", "run", "--with", "hf_xet", "acestep-download", "--model", m["package"]], ACE)
            except Exception as e:
                common.log("weights", "ACE-Step pre-download skipped (downloads lazily on first use)", err=str(e)[:200])
                continue
            path = os.path.join(ACE, "checkpoints")
        else:
            continue
        observed["models"].append({"id": m["id"], "seconds": secs, "dir_bytes_after": _du(path)})
        common.log("weights", "installed", model=m["id"], seconds=secs)
    common.atomic_write_json(os.path.join(common.WORK, "models.observed.json"), observed, 0o644)
    return observed


# Optional weights the running app downloads itself, by installer type -> its download endpoint.
APP_DOWNLOADS = {
    "remiqora-part": "/api/engines/parts/%s/download",          # ACE-Step Base ("Add a part")
    "remiqora-sa3": "/api/sa3-weights/%s/download",             # Stable Audio 3 checkpoints (gated ones need the HF token)
    "remiqora-assistant": "/api/assistant/models/%s/download",  # prompt assistant model ("Owner/Name")
}


def request_parts(lock_path, base_url, hf_token=True, sleep=time.sleep, busy_wait_s=30, max_busy_tries=240):
    """Ask the running Remiqora to download optional weights (non-fatal, run in a background thread).
    Remiqora downloads one model at a time per family and answers 409 "... one at a time" while busy: wait and retry.
    Without a Hugging Face token, gated checkpoints are replaced by their open "fallback_without_token" variant."""
    import urllib.error
    import urllib.request
    for m in json.load(open(lock_path))["models"]:
        path = APP_DOWNLOADS.get(m.get("installer"))
        if not path or not m.get("enabled", True):
            continue
        package = m["package"] if hf_token or not m.get("fallback_without_token") else m["fallback_without_token"]
        for _ in range(max_busy_tries):
            try:
                req = urllib.request.Request(base_url + path % package, data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=60) as r:
                    common.log("weights", "download requested", model=m["id"], package=package, status=r.status)
                break
            except urllib.error.HTTPError as e:
                detail = e.read()[:300].decode(errors="replace")
                if e.code == 409 and "one at a time" in detail:
                    sleep(busy_wait_s)
                    continue
                common.log("weights", "download request refused (install it from the Models page)", model=m["id"], status=e.code, err=detail[:200])
                break
            except Exception as e:
                common.log("weights", "download request failed (install it from the Models page)", model=m["id"], err=str(e)[:200])
                break


if __name__ == "__main__":
    print(json.dumps(ensure(sys.argv[1] if len(sys.argv) > 1 else "/opt/rmq/models.lock.json")))
