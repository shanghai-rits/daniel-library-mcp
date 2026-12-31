"""Authenticated Ask bundle editor and atomic library snapshots."""
import asyncio
import base64
import functools
import hmac
import json
import os
import tempfile
import threading
from pathlib import Path

import httpx
from PIL import Image
from starlette.responses import JSONResponse, PlainTextResponse

import library as lib
from view import template

ROOT = Path(lib.BASE_DIR)
TOKEN = os.getenv("ASK_DATA_TOKEN")
URL = os.getenv("ASK_DATA_URL", "").rstrip("/") + "/mcp-data/library-map"
LOCK = threading.RLock()
wake = threading.Event()
active = None
version = None
floors = ["5F", "6F"]


def consistent(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with LOCK:
            return fn(*args, **kwargs)
    return run


def seed():
    rows = lib._load_rows()
    for row, pid in zip(rows, lib._assign_place_ids(rows)):
        row.update(id=pid, aliases="")
    return dict(locations=rows, corridors=json.loads((ROOT/"corridors.json").read_text()),
                closures=[], images={f: base64.b64encode((ROOT/"maps"/(f.lower()+"_base.jpg")).read_bytes()).decode() for f in floors})


def require(ok, label):
    if not ok:
        raise ValueError(label)


def prepare(data, root):
    maps = root/"maps"
    small = root/"src"/"static"
    maps.mkdir()
    small.mkdir(parents=True)
    ids = set()
    transit = {}
    graph = data["corridors"]
    require(sorted(graph) == floors, "Expected 5F and 6F")
    for f in floors:
        filename = f.lower()+"_base.jpg"
        path = maps/filename
        path.write_bytes(base64.b64decode(data["images"][f], validate=True))
        with Image.open(path) as im, Image.open(ROOT/"maps"/filename) as original:
            require(im.format in ("JPEG","PNG") and im.size == original.size, f+" needs a JPEG or PNG of size "+str(original.size))
            im.draft("RGB", (im.width//4, im.height//4))
            im.thumbnail((original.width//4, original.height//4))
            im.save(small/(f.lower()+"_small.webp"),"WEBP", quality=65)
            w,h = original.size

        def point(p):
            x,y = lib._xy(p)
            require(0 <= x < w and 0 <= y < h, f+" point outside image "+str(p))

        g = graph[f]
        require(g["map_file"] == filename and g["waypoints"] and g["edges"], "Missing graph for "+f)
        for p in g["waypoints"].values():
            point(p)
        for a,b in g["walls"]:
            point(a)
            point(b)
            require(a != b, "Empty wall")
        for a,b in g["edges"]:
            require(a != b and a in g["waypoints"] and b in g["waypoints"], "Invalid edge "+str([a,b]))
            require(not any(lib._segments_cross(lib._xy(g["waypoints"][a]), lib._xy(g["waypoints"][b]), lib._xy(u), lib._xy(v)) for u,v in g["walls"]), "Edge crosses a wall: "+str([a,b]))
        transit[f] = set()
        for r in data["locations"]:
            require(r["floor"] in floors, "Unknown floor")
            if r["floor"] != f:
                continue
            require(r["id"] and r["id"] not in ids and r["name"].strip() and r["type"] in ("Room","Facility","Shelf","Transit"), "Invalid or duplicate location "+r["id"])
            require(all(isinstance(r.get(k,""),str) for k in ("aliases","call_start","call_end","id")), "Expected text fields")
            require(r["id"] == r["id"].lower() and r["id"].strip(), "Invalid place ID")
            ids.add(r["id"])
            point([int(r["x"]),int(r["y"])])
            r.update(x=str(int(r["x"])),y=str(int(r["y"])),map_file=filename)
            if r["type"] == "Transit":
                require(r["call_start"] and r["call_start"] not in transit[f], "Duplicate transit")
                transit[f].add(r["call_start"])
    require(transit["5F"] == transit["6F"] and "ELEVATOR" in transit["5F"], "Pair stairs and elevator on both floors")
    require(any("entrance" in r["name"].lower() for r in data["locations"]), "Entrance required")
    (root/"corridors.json").write_text(json.dumps(graph))
    (root/"status.json").write_text(json.dumps(dict(source="Ask",closures=data["closures"])))


def install(data, keep=False, query=None):
    global active
    folder = tempfile.TemporaryDirectory()
    root = Path(folder.name)
    try:
        prepare(data,root)
    except Exception:
        folder.cleanup()
        raise
    with LOCK:
        old = {k:getattr(lib,k) for k in ("BASE_DIR","MAPS_DIR","STATUS_FILE","CORRIDORS_FILE","CORRIDORS","_CORRIDORS_MTIME","LIVE_ROWS")}
        previous = template.BASE_DIR, template.STATIC_DIR
        try:
            lib.BASE_DIR = template.BASE_DIR = str(root)
            lib.MAPS_DIR = str(root/"maps")
            template.STATIC_DIR = str(root/"src"/"static")
            lib.STATUS_FILE = str(root/"status.json")
            lib.CORRIDORS_FILE = str(root/"corridors.json")
            lib.CORRIDORS = lib.load_corridors()
            lib._CORRIDORS_MTIME = os.path.getmtime(lib.CORRIDORS_FILE)
            lib.LIVE_ROWS = data["locations"]
            lib.get_library_status()
            if query:
                return lib.get_route(query["destination"],query.get("start"),query.get("accessible",False)).model_dump()
            if keep:
                if active:
                    active.cleanup()
                active = folder
            return {"locations":len(lib.LIVE_ROWS)}
        finally:
            if active is not folder:
                vars(lib).update(old)
                template.BASE_DIR,template.STATIC_DIR = previous
                folder.cleanup()


def poll():
    global version
    headers = {"Authorization":"Bearer "+TOKEN}
    with httpx.Client(headers=headers,timeout=15,trust_env=False) as client:
        while True:
            wake.clear()
            try:
                res = client.get(URL+"/data",headers={"If-None-Match":version or ""})
                if res.status_code not in (304,404):
                    payload = res.raise_for_status().json()
                    require(payload["schemaVersion"]==1,"Unsupported map version")
                    install(payload["bundle"],True)
                    client.post(URL+"/applied",json={"versionId":payload["versionId"]}).raise_for_status()
                    version = res.headers["etag"]
            except Exception as exc:
                print("Map refresh failed:",type(exc).__name__,str(exc)[:180],flush=True)
            wake.wait(5)


def bind(mcp):
    initial = seed()

    @mcp.resource("ui://nav/map-editor.html", name="map_editor", mime_type="text/html;profile=mcp-app")
    def editor_html() -> str:
        return (ROOT/"editor.html").read_text()

    @mcp.custom_route("/ask/webhooks/data-updated",methods=["POST"])
    @mcp.custom_route("/ask/editor/{op}",methods=["POST"])
    async def editor(request):
        if not TOKEN or not hmac.compare_digest(request.headers.get("authorization",""),"Bearer "+TOKEN):
            return PlainTextResponse("Forbidden",403)
        op = request.path_params.get("op")
        if not op:
            if (await request.json())["key"] != "library-map":
                return JSONResponse({"error":"unknown key"},404)
            wake.set()
            return JSONResponse({})
        if request.headers.get("x-data-key") != "library-map":
            return PlainTextResponse("Unknown source",404)

        if op == "seed":
            return JSONResponse(initial)
        try:
            data = await request.json()
            if op == "preview":
                return JSONResponse(await asyncio.to_thread(install,data["bundle"],False,data["query"]))
            if op == "save":
                return JSONResponse(await asyncio.to_thread(install,data))
        except Exception as exc:
            return PlainTextResponse(str(exc)[:300],400)
        return PlainTextResponse("Unknown operation",404)
    threading.Thread(target=poll,daemon=True).start()
