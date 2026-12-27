"""Progressive-web-app assets: icons, manifest and service worker."""

import os

from io import BytesIO
from django.http import (
    HttpResponse,
    JsonResponse,
)
try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False


def _icon_png(size):
    """Generate a simple square icon with a white 'E' on indigo background."""
    if not PIL_AVAILABLE:
        return None
    img = Image.new("RGB", (size, size), (79, 70, 229))  # indigo-600
    draw = ImageDraw.Draw(img)
    # Draw letter E
    try:
        font = ImageFont.truetype("arial.ttf", int(size * 0.6))
    except Exception:
        font = ImageFont.load_default()
    text = "E"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = (size - tw) // 2 - bbox[0]
    y = (size - th) // 2 - bbox[1]
    draw.text((x, y), text, fill=(255, 255, 255), font=font)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_ICON_CACHE = {}


def pwa_icon(request, size):
    size = int(size)
    if size not in (192, 512, 180, 32, 16):
        size = 192
    if size not in _ICON_CACHE:
        # Prefer committed icon file (works without Pillow in production).
        # Icons live in tracker/icons/; this module is tracker/views/pwa.py,
        # so go one directory up from the old views.py location.
        icon_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "icons",
            f"icon-{size}.png",
        )
        data = None
        if os.path.exists(icon_path):
            with open(icon_path, "rb") as f:
                data = f.read()
        if data is None:
            data = _icon_png(size)
        if data is None:
            return HttpResponse(status=404)
        _ICON_CACHE[size] = data
    return HttpResponse(_ICON_CACHE[size], content_type="image/png")


def pwa_manifest(request):
    base = request.build_absolute_uri("/").rstrip("/")
    data = {
        "name": "Empire",
        "short_name": "Empire",
        "description": "Multi-shop profit tracker",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#4f46e5",
        "orientation": "any",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return JsonResponse(data, content_type="application/manifest+json")


def pwa_service_worker(request):
    # ``no-cache`` makes the browser revalidate the script on its update
    # check instead of serving a day-old worker from HTTP cache, so a fixed
    # worker (like this one) reaches phones promptly.
    js = """
const CACHE_NAME = 'empire-v3';
const SHELL = ['/'];
const OFFLINE_HTML = '<!doctype html><html lang="en"><head><meta charset="utf-8">'
  + '<meta name="viewport" content="width=device-width, initial-scale=1">'
  + '<title>Empire</title></head><body style="font-family:system-ui,sans-serif;'
  + 'text-align:center;padding:3rem 1.5rem;color:#1e293b">'
  + '<h1 style="font-size:1.25rem">You appear to be offline</h1>'
  + '<p>The connection could not be completed. Check your data or Wi-Fi, '
  + 'then try again — this page reloads by itself once you are back online.</p>'
  + '<button onclick="location.reload()" style="padding:.6rem 1.2rem;'
  + 'border-radius:.5rem;border:0;background:#4f46e5;color:#fff;font-weight:600">Try again</button>'
  + "<script>window.addEventListener('online',()=>location.reload());</script>"
  + '</body></html>';
function putInCache(req, res) {
  const copy = res.clone();
  caches.open(CACHE_NAME).then((c) => c.put(req, copy)).catch(() => {});
}
self.addEventListener('install', (event) => {
  // A failed shell fetch (e.g. installed on a flaky connection) must not
  // abort the whole installation.
  event.waitUntil(
    caches.open(CACHE_NAME).then((c) => c.addAll(SHELL)).catch(() => {})
  );
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});
self.addEventListener('fetch', (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (req.method !== 'GET') return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname === '/sw.js' || url.pathname === '/manifest.json') return;
  if (url.pathname.startsWith('/api/')) return;
  if (req.mode === 'navigate') {
    // Network first, no timeout: on slow-but-working data a long load must
    // still succeed instead of being cut off as "offline". Pages ARE cached
    // now (v2 never cached HTML), so a failure falls back to the last good
    // copy of this exact page before giving up. One immediate retry covers
    // the classic Wi-Fi <-> data switch where the first request dies.
    event.respondWith(
      fetch(req).then((res) => {
        if (res.ok) putInCache(req, res);
        return res;
      }).catch(async () => {
        const cached = await caches.match(req);
        if (cached) return cached;
        try {
          const res = await fetch(req);
          if (res.ok) putInCache(req, res);
          return res;
        } catch (err) {
          return new Response(OFFLINE_HTML, {
            status: 503,
            headers: {'Content-Type': 'text/html'}
          });
        }
      })
    );
    return;
  }
  // Static assets: cache-first with background revalidation.
  event.respondWith(
    caches.match(req).then((cached) => {
      const network = fetch(req).then((res) => {
        if (res.ok) putInCache(req, res);
        return res;
      }).catch(() => cached);
      return cached || network;
    })
  );
});
"""
    response = HttpResponse(js.strip(), content_type="application/javascript")
    response["Cache-Control"] = "no-cache"
    return response
