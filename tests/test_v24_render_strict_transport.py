"""Stage3: strict output, request shape and hard total network deadline."""
import base64
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image

from workshop_api.render_client_v1 import PostRenderClient, render_deadline
from workshop_api.render_response import validate_render_data


def png(size=(1000, 700), rgba=(1, 2, 3, 255)):
    stream = io.BytesIO()
    Image.new('RGBA', size, rgba).save(stream, format='PNG')
    return base64.b64encode(stream.getvalue()).decode()


def frame():
    return dict(view='front', azimuth=0, elevation=0, image=png(), span=100,
                center=[0, 0, 0], right=[1, 0, 0], up=[0, 1, 0], selected='',
                approximate=False, originalTriangles=12, renderedTriangles=12)


@pytest.mark.parametrize('change', [
    {'image': 'iVBORw0KGgo'}, {'image': png((100, 70))},
    {'image': png(rgba=(1, 2, 3, 0))}, {'right': [1, 1, 0]},
    {'up': [1, 0, 0]}, {'span': 0}, {'center': [0, 0, float('inf')]},
    {'layer': png()}, {'approximate': True}, {'renderedTriangles': 11},
    {'selected': 'other'}, {'rawGeometry': 'forbidden'},
])
def test_strict_exact_frame(change):
    options = {'nodes': [{'id': 'box'}]}
    assert validate_render_data('frame', frame(), point_count=0, strict=True, options=options)
    with pytest.raises(HTTPException) as e:
        validate_render_data('frame', frame() | change, point_count=0, strict=True, options=options)
    assert e.value.status_code == 502


def test_strict_point_modes():
    exact = {k:v for k,v in frame().items() if k not in
             {'approximate', 'originalTriangles', 'renderedTriangles'}}
    assert validate_render_data('frame', exact | {'selected': 'box'}, point_count=1,
                                strict=True, options={'nodes':[{'id':'box'}]})
    assert validate_render_data('frame', {'distance': 12.5}, point_count=2, strict=True)
    for points,payload in [(0, {'distance':0}), (1,exact), (2,frame()), (0,exact)]:
        with pytest.raises(HTTPException):
            validate_render_data('frame', payload, point_count=points, strict=True)


def test_strict_rig_and_preview():
    control = {'name':'軸1','type':'revolute','lower':-1,'upper':1,'default':0}
    assert validate_render_data('rig', {'links':['連杆'],'controls':[control]},strict=True)
    with pytest.raises(HTTPException):
        validate_render_data('rig', {'links':['a','a'],'controls':[control]},strict=True)
    with pytest.raises(HTTPException):
        validate_render_data('rig', {'links':['a'],'controls':[control,control]},strict=True)
    views = dict.fromkeys(('front','back','left','right','top','bottom'), png((512,360)))
    assert validate_render_data('preview-six',{'views':views},strict=True)
    with pytest.raises(HTTPException):
        validate_render_data('preview-views',{'views':views},strict=True)
    views['iso'] = png((512,360))
    assert validate_render_data('preview-views',{'views':views},strict=True)


def test_real_http_trickle_does_not_reset_overall_deadline():
    done = threading.Event()
    calls = []
    class Slow(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            body = json.dumps({'code':0,'message':'OK','data':{'ready':True,'backend':'OSMesa'}}).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            try:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(.04)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                done.set()
        def log_message(self,*_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1',0), Slow)
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=httpx.Timeout(2),trust_env=False) as client:
            render = PostRenderClient(client,origin=f'http://127.0.0.1:{server.server_port}',
                                      token='test-token-at-least-24-characters', canonical=True,
                                      strict=True,hard_deadline=True)
            started = time.monotonic()
            ctx=render_deadline.set(started+.5)
            try:
                with pytest.raises(HTTPException) as e:
                    render.call('health')
            finally:
                render_deadline.reset(ctx)
            elapsed = time.monotonic()-started
            assert e.value.status_code==503 and elapsed < 1.5 and calls==['/health/ready']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert done.wait(2)


def test_rollback_exact_display_accepts_new_stats_but_never_proxy_or_pick_stats():
    legacy = {"image": "iVBORw0KGgoAAAA"}
    exact = legacy | {"approximate": False, "originalTriangles": 1_500_000,
                      "renderedTriangles": 1_500_000}
    assert validate_render_data("frame", legacy, point_count=0) == legacy
    assert validate_render_data("frame", exact, point_count=0) == exact
    for payload, point_count in (
        (exact | {"originalTriangles": 1_500_001}, 0),
        (exact | {"approximate": True}, 0),
        (exact | {"originalTriangles": True}, 0),
        (legacy | {"approximate": False}, 0),
        (exact, 1), (exact | {"distance": 1.0}, 2),
    ):
        with pytest.raises(HTTPException):
            validate_render_data("frame", payload, point_count=point_count)
    with pytest.raises(HTTPException):
        validate_render_data("preview-six", {"views": {}} | exact, point_count=0)


def test_catalog_hq_request_hint_and_flexible_stored_png():
    from workshop_api.protected_png import validate_provider_preview
    from workshop_api.robot_library_import import verify_catalog_png

    names = ('front', 'back', 'left', 'right', 'top', 'bottom', 'iso')
    hq = png((768, 540))
    legacy = png((512, 360))
    opts = {"catalogQuality": True}
    assert validate_render_data("preview-views", {"views": dict.fromkeys(names, hq)},
                                strict=True, options=opts)
    assert validate_render_data("preview-views", {"views": dict.fromkeys(names, legacy)},
                                strict=True, options=opts)
    # Catalog quality is still a request hint, but valid display PNGs
    # are accepted at their actual returned resolution regardless of that hint.
    assert validate_render_data("preview-views", {"views": dict.fromkeys(names, hq)}, strict=True)
    assert validate_render_data("preview-six", {"views": dict.fromkeys(names[:-1], hq)},
                                strict=True, options=opts)
    assert validate_render_data("preview-views", {"views": dict.fromkeys(names, png((769, 540)))},
                                strict=True, options=opts)
    verify_catalog_png(base64.b64decode(hq))
    verify_catalog_png(base64.b64decode(legacy))
    verify_catalog_png(base64.b64decode(png((769, 540))))
    validate_provider_preview(base64.b64decode(hq))



@pytest.mark.parametrize("mode,expected_calls,expected_code", [
    ("busy", 2, 0),
    ("busy_forever", 4, 503),
    ("ordinary_503", 1, 503),
    ("malformed_busy", 1, 503),
    ("background_busy", 1, 503),
])
def test_foreground_only_retries_explicit_native_precompute_busy(mode, expected_calls, expected_code, monkeypatch):
    from workshop_api import render_client_v1 as transport

    # Real HTTP exercises the production hard-deadline transport, not MockTransport.
    calls = []
    busy = {"code": 503, "message": "Render worker busy", "data": None}
    class Native(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers.get("content-length", 0)))
            if mode == "busy" and len(calls) > 1:
                status, data = 200, {"code":0, "message":"OK", "data":frame()}
            else:
                status, data = 503, dict(busy)
                if mode == "ordinary_503":
                    data["message"] = "Render compute timed out"
                if mode == "malformed_busy":
                    data["data"] = {}
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if status == 503:
                self.send_header("Retry-After", "1")
            self.end_headers()
            self.wfile.write(raw)
        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Native)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Short deterministic delays for this wire-contract test alone.
    monkeypatch.setattr(transport, "_BUSY_DELAYS", (0.05, 0.05, 0.05))
    monkeypatch.setattr(transport.random, "uniform", lambda *_: 0.0)
    token = transport.render_foreground.set(mode != "background_busy")
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            render = PostRenderClient(client, origin=f"http://127.0.0.1:{server.server_port}",
                token="test-token-at-least-24-characters", canonical=True, strict=True,
                hard_deadline=True)
            if expected_code:
                with pytest.raises(HTTPException) as error:
                    render.call("frame", {"asset": b"glTF"}, nodes=[{"id":"box"}])
                assert error.value.status_code == expected_code
            else:
                assert render.call("frame", {"asset": b"glTF"}, nodes=[{"id":"box"}])["image"]
        assert len(calls) == expected_calls
    finally:
        transport.render_foreground.reset(token)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

def test_dynamic_frame_requires_requested_dimensions_on_every_bitmap():
    size = (400, 1000)
    payload = frame() | {"image": png(size), "background": png(size), "layer": png(size)}
    opts = {"viewport": list(size)}
    assert validate_render_data("frame", payload, point_count=0, strict=True, options=opts)
    for key in ("image", "background", "layer"):
        with pytest.raises(HTTPException) as exc:
            validate_render_data("frame", payload | {key: png()}, point_count=0, strict=True, options=opts)
        assert exc.value.status_code == 502

def test_long_native_names_follow_catalog_bounds_not_scene_alias_bounds():
    link = "連" * 255
    joint = "軸" * 255
    control = {"name": joint, "type": "revolute", "lower": -1, "upper": 1, "default": 0}
    assert validate_render_data("rig", {"links": [link], "controls": [control]}, strict=True)
    exact = {k: v for k, v in frame().items() if k not in
             {"approximate", "originalTriangles", "renderedTriangles"}}
    assert validate_render_data("frame", exact | {"selected": "box", "linkId": link},
                                point_count=1, strict=True, options={"nodes": [{"id": "box"}]})
    with pytest.raises(HTTPException):
        validate_render_data("rig", {"links": [link + "X"], "controls": []}, strict=True)
    with pytest.raises(HTTPException):
        validate_render_data("frame", exact | {"selected": "box", "linkId": link + "X"},
                             point_count=1, strict=True, options={"nodes": [{"id": "box"}]})
