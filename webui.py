"""LAN web console server for ETS2 Coach Sidecar (stdlib ThreadingHTTPServer)."""
from collections import deque
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

from speech import (AudioLibrary, DEFAULT_EDGE_VOICES, DEPART_BEEP_COUNT,
                    DEPART_BEEP_GAP_MS, EVENTS, LANGUAGES, ROOT,
                    SPECIAL_EVENTS, Scripts, Utterance, apply_volume,
                    clean_stop_text, edge_rate_for, edge_voices, installed_voices,
                    parse_rate_value, resource_path, sapi_rate_for)

WEB_DIR = resource_path("web")
ACTIVE, DEPARTED, ARRIVED, PAUSED, COMPLETED = (1, 2, 4, 8, 16)
MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}
DEMO_STOPS = (
    ("origin", "始发站", "city"),
    ("alpha", "科隆", "city"),
    ("beta", "杜塞尔多夫", "city"),
)
SPECIAL_EVENT_NAMES = {
    "depart": "发车安全提示",
    "refuel": "加油站安全提示",
}


def _is_usable_lan_ip(ip):
    if not ip or ip.startswith(("127.", "169.254.", "0.")):
        return False
    # Exclude RFC 2544 benchmark / common VPN TUN virtual adapters (198.18.0.0/15).
    if ip.startswith(("198.18.", "198.19.")):
        return False
    return True


def _lan_ip_priority(ip):
    # Prefer typical home/office LAN ranges; deprioritize VirtualBox/host-only (.56.1, .137.1).
    if ip.startswith("192.168."):
        return (2 if ip.endswith((".56.1", ".137.1")) else 0, ip)
    if ip.startswith("10."):
        return (1, ip)
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return (1, ip)
    return (3, ip)


def detect_lan_urls(host, port):
    """Return local and LAN-reachable URLs for the running web console."""
    local_url = f"http://127.0.0.1:{port}"
    if host not in ("0.0.0.0", "", "::"):
        return local_url, [f"http://{host}:{port}"] if host != "127.0.0.1" else []
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            primary = sock.getsockname()[0]
            if _is_usable_lan_ip(primary):
                ips.append(primary)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_usable_lan_ip(ip) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    ips.sort(key=_lan_ip_priority)
    return local_url, [f"http://{ip}:{port}" for ip in ips]


class CoachRuntime:
    """Thread-safe shared state bridging coach.py telemetry loop and web console."""

    def __init__(self, settings, scripts, speaker=None, stations=None,
                 config_path=None, mode="live", threshold=5000):
        self.lock = threading.RLock()
        self.settings = settings
        self.scripts = scripts
        self.speaker = speaker
        self.stations = stations
        self.config_path = Path(config_path).resolve() if config_path else None
        self.mode = mode
        self.threshold = threshold
        self._library = speaker.library if speaker is not None else AudioLibrary(settings)
        self._sample = None
        self._history = deque(maxlen=40)
        self._voice_cache = {}
        self._last_saved = None

    def update_sample(self, sample):
        with self.lock:
            self._sample = sample

    def record_announcement(self, event_name, stop_id, stop_name, stage, messages,
                            source="telemetry", distance=None):
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "event": event_name,
            "stop_id": stop_id,
            "stop_name": stop_name,
            "stage": stage,
            "source": source,
            "distance_m": None if distance is None else round(distance, 1),
            "utterances": [m.record() for m in messages],
        }
        with self.lock:
            self._history.appendleft(entry)

    def _localized_names(self, stop_id, fallback):
        scripts = self.scripts
        return {lang: scripts.station(stop_id, lang, fallback) for lang in LANGUAGES}

    def _stop_has_coords(self, stop_id, stop_type, market):
        if self.stations is None:
            return None
        if stop_type in ("viewpoints", "viewpoint") or stop_id.startswith("album.viewpoints."):
            key = ("viewpoint", stop_id.removeprefix("album.viewpoints."))
            return self.stations.points.get(key) is not None
        if stop_type != "city":
            return None
        kind = {"quick_job": "line", "company_job": "line", "tourist_job": "tourist"}.get(market, "line")
        point = self.stations.points.get((kind, stop_id))
        if point is None and kind == "tourist" and (kind, stop_id) not in self.stations.points:
            point = self.stations.points.get(("line", stop_id))
        return point is not None

    def _build_route_payload(self, sample):
        if sample and (sample.flags & ACTIVE) and sample.route:
            stops = []
            origin = sample.route[0].source
            origin_fallback = clean_stop_text(origin.name) or origin.id.removeprefix("album.viewpoints.").replace("_", " ")
            stops.append({
                "index": 0,
                "role": "origin",
                "stage": None,
                "id": origin.id,
                "name": origin_fallback,
                "localized": self._localized_names(origin.id, origin_fallback),
                "status": "origin",
                "has_coords": None,
            })
            last_stage = len(sample.route) - 1
            for idx, leg in enumerate(sample.route):
                dest = leg.destination
                dest_fallback = clean_stop_text(dest.name) or dest.id.removeprefix("album.viewpoints.").replace("_", " ")
                if leg.flags & ARRIVED:
                    status = "arrived"
                elif idx == sample.stage:
                    status = "arrived" if (sample.flags & ARRIVED) else "active"
                elif idx < sample.stage:
                    status = "arrived"
                else:
                    status = "upcoming"
                stops.append({
                    "index": idx + 1,
                    "role": "terminal" if idx == last_stage else "intermediate",
                    "stage": idx,
                    "id": dest.id,
                    "name": dest_fallback,
                    "localized": self._localized_names(dest.id, dest_fallback),
                    "status": status,
                    "has_coords": self._stop_has_coords(dest.id, dest.type, sample.market),
                })
            title = " → ".join(s["name"] for s in stops)
            return {"is_live": True, "title": title, "stops": stops}

        # Demo fallback route for offline previewing when no game trip is active.
        stops = []
        for idx, (sid, sname, stype) in enumerate(DEMO_STOPS):
            role = "origin" if idx == 0 else ("terminal" if idx == len(DEMO_STOPS) - 1 else "intermediate")
            stops.append({
                "index": idx,
                "role": role,
                "stage": None if idx == 0 else idx - 1,
                "id": sid,
                "name": sname,
                "localized": self._localized_names(sid, sname),
                "status": "origin" if idx == 0 else ("active" if idx == 1 else "upcoming"),
                "has_coords": True if idx > 0 else None,
            })
        return {
            "is_live": False,
            "title": " → ".join(s["name"] for s in stops) + "（模拟线路）",
            "stops": stops,
        }

    def _build_telemetry_payload(self, sample):
        if self.mode == "web_only":
            return {
                "connected": False,
                "active": False,
                "state": "web_only",
                "state_label": "独立控制台模式（可随时试听与调参）",
                "stage": None,
                "count": 0,
                "speed_kmh": None,
                "nav_m": None,
                "distance_m": None,
                "has_coords": None,
                "stop_id": "",
                "stop_name": "",
                "market": "",
            }
        if sample is None:
            return {
                "connected": False,
                "active": False,
                "state": "disconnected",
                "state_label": "等待 V2 遥测桥 / 恢复游戏",
                "stage": None,
                "count": 0,
                "speed_kmh": None,
                "nav_m": None,
                "distance_m": None,
                "has_coords": None,
                "stop_id": "",
                "stop_name": "",
                "market": "",
            }
        if not (sample.flags & ACTIVE):
            return {
                "connected": True,
                "active": False,
                "state": "idle",
                "state_label": "已连接游戏 · 等待客运任务",
                "stage": None,
                "count": 0,
                "speed_kmh": round(abs(sample.speed) * 3.6, 1) if math.isfinite(sample.speed) else None,
                "nav_m": None,
                "distance_m": None,
                "has_coords": None,
                "stop_id": "",
                "stop_name": "",
                "market": "",
            }
        if sample.flags & PAUSED:
            state, label = "paused", "游戏已暂停"
        elif sample.flags & ARRIVED:
            state, label = "arrived", "已到站"
        elif sample.flags & DEPARTED:
            state, label = "driving", "行驶中"
        else:
            state, label = "waiting", "待发车"

        has_coords = False
        distance_m = None
        if self.stations is not None:
            point = self.stations.lookup(sample)
            has_coords = point is not None
            pos = (sample.x, sample.z) if math.isfinite(sample.x) and math.isfinite(sample.z) else None
            scale = sample.scale if math.isfinite(sample.scale) and 1 <= sample.scale <= 30 else None
            scaled = math.dist(point, pos) * scale if point and pos and scale else None
            terminal = sample.stage == sample.count - 1
            if terminal and math.isfinite(sample.nav) and sample.nav > 0:
                distance_m = round(max(sample.nav, scaled) if scaled is not None else sample.nav)
            elif scaled is not None:
                distance_m = round(scaled)
        return {
            "connected": True,
            "active": True,
            "state": state,
            "state_label": label,
            "stage": sample.stage,
            "count": sample.count,
            "speed_kmh": round(abs(sample.speed) * 3.6, 1) if math.isfinite(sample.speed) else None,
            "nav_m": round(sample.nav) if math.isfinite(sample.nav) and sample.nav >= 0 else None,
            "distance_m": distance_m,
            "has_coords": has_coords,
            "stop_id": sample.stop,
            "stop_name": clean_stop_text(sample.name) or sample.stop.removeprefix("album.viewpoints.").replace("_", " "),
            "market": sample.market,
        }

    def snapshot(self):
        with self.lock:
            settings = self.settings
            scripts = self.scripts
            sample = self._sample
            base_dir = self.config_path.parent if self.config_path else ROOT
            settings_dict = settings.to_dict(base_dir=base_dir)
            settings_dict["effective_voices"] = {
                lang: ((settings.voices or {}).get(lang, "").strip() or DEFAULT_EDGE_VOICES[lang])
                for lang in LANGUAGES
            }
            settings_dict["effective_rates"] = {
                lang: edge_rate_for(settings, lang) for lang in LANGUAGES
            }
            settings_dict["effective_sapi_rates"] = {
                lang: sapi_rate_for(settings, lang) for lang in LANGUAGES
            }
            playback = self.speaker.status() if self.speaker is not None else {
                "speaking": False,
                "now_playing": None,
                "prewarm": {"running": False, "total": 0, "cached": 0, "ready": 0, "failed": 0},
            }
            playback["pc_available"] = self.speaker is not None
            stations_list = [
                {"id": sid, "localized": {lang: scripts.station(sid, lang, sid) for lang in LANGUAGES}}
                for sid in scripts.names.keys()
            ]
            return {
                "mode": self.mode,
                "telemetry": self._build_telemetry_payload(sample),
                "route": self._build_route_payload(sample),
                "settings": settings_dict,
                "playback": playback,
                "styles": list(scripts.styles.keys()),
                "events": list(EVENTS),
                "languages": list(LANGUAGES),
                "stations": stations_list,
                "history": list(self._history),
                "config_path": self.config_path.name if self.config_path else None,
                "last_saved": self._last_saved,
            }

    def apply_settings_patch(self, patch):
        if not isinstance(patch, dict):
            raise ValueError("settings payload must be a JSON object")
        with self.lock:
            cur = self.settings
            updates = {}
            tts_changed = False

            if "volume" in patch:
                updates["volume"] = int(patch["volume"]) if type(patch["volume"]) is not bool else patch["volume"]
            if "gap_ms" in patch:
                updates["gap_ms"] = int(patch["gap_ms"]) if type(patch["gap_ms"]) is not bool else patch["gap_ms"]
            if "languages" in patch:
                if not isinstance(patch["languages"], list):
                    raise ValueError("languages must be a list")
                updates["languages"] = tuple(patch["languages"])
                tts_changed = True
            if "style" in patch:
                updates["style"] = patch["style"]
                tts_changed = True
            if "tts_engine" in patch:
                updates["tts_engine"] = patch["tts_engine"]
                tts_changed = True
            if "fallback_engine" in patch:
                val = patch["fallback_engine"]
                updates["fallback_engine"] = "none" if val is None else val
            if "rate" in patch:
                raw_rate = patch["rate"]
                if isinstance(raw_rate, str) and raw_rate.lstrip("+-").isdigit():
                    raw_rate = int(raw_rate)
                updates["rate"] = parse_rate_value(raw_rate, "rate")
                tts_changed = True
            if "rates" in patch:
                if not isinstance(patch["rates"], dict):
                    raise ValueError("rates must be an object")
                merged_rates = dict(cur.rates or {})
                for lang, value in patch["rates"].items():
                    if value is None or value == "":
                        merged_rates.pop(lang, None)
                    else:
                        if isinstance(value, str) and value.lstrip("+-").isdigit():
                            value = int(value)
                        merged_rates[lang] = parse_rate_value(value, f"rates.{lang}")
                updates["rates"] = merged_rates
                tts_changed = True
            if "voices" in patch:
                if not isinstance(patch["voices"], dict):
                    raise ValueError("voices must be an object")
                merged_voices = dict(cur.voices or {})
                for lang, value in patch["voices"].items():
                    if value is None:
                        merged_voices.pop(lang, None)
                    else:
                        merged_voices[lang] = value
                updates["voices"] = merged_voices
                tts_changed = True
            if "sapi_voices" in patch:
                if not isinstance(patch["sapi_voices"], dict):
                    raise ValueError("sapi_voices must be an object")
                merged_sapi = dict(cur.sapi_voices or {})
                for lang, value in patch["sapi_voices"].items():
                    if value is None:
                        merged_sapi.pop(lang, None)
                    else:
                        merged_sapi[lang] = value
                updates["sapi_voices"] = merged_sapi
            if "chime" in patch:
                raw_chime = patch["chime"]
                if type(raw_chime) is bool:
                    updates["chime"] = replace(cur.chime, enabled=raw_chime)
                elif isinstance(raw_chime, dict):
                    chime_updates = {}
                    if "enabled" in raw_chime:
                        chime_updates["enabled"] = raw_chime["enabled"]
                    if "volume" in raw_chime:
                        val = raw_chime["volume"]
                        chime_updates["volume"] = int(val) if type(val) is not bool else val
                    if "gap_ms" in raw_chime:
                        val = raw_chime["gap_ms"]
                        chime_updates["gap_ms"] = int(val) if type(val) is not bool else val
                    updates["chime"] = replace(cur.chime, **chime_updates)
                else:
                    raise ValueError("chime must be an object or boolean")
            if "prewarm" in patch:
                updates["prewarm"] = patch["prewarm"]

            new_settings = replace(cur, **updates)
            new_settings.validate()
            new_scripts = Scripts(new_settings)
            self.settings = new_settings
            self.scripts = new_scripts
            if self.speaker is not None:
                self.speaker.update_settings(new_settings)
            else:
                self._library.settings = new_settings

            if tts_changed and self.speaker is not None and new_settings.prewarm:
                if self._sample and (self._sample.flags & ACTIVE) and self._sample.route:
                    planned = (
                        new_scripts.render_route(
                            self._sample, include_approach=(self.threshold > 0), start_stage=self._sample.stage
                        )
                        + new_scripts.render_special_events()
                    )
                else:
                    planned = new_scripts.render_special_events()
                self.speaker.prewarm(planned)
        return self.snapshot()

    def save_settings(self):
        with self.lock:
            if self.config_path is None:
                raise ValueError("未指定配置文件路径，无法保存")
            self.settings.save(self.config_path)
            self._last_saved = time.strftime("%H:%M:%S")
            return {"saved": True, "path": str(self.config_path), "last_saved": self._last_saved}

    def render_preview_messages(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        with self.lock:
            settings = self.settings
            scripts = self.scripts
            sample = self._sample

        custom_text = payload.get("text")
        if custom_text is not None:
            custom_text = str(custom_text).strip()
            if not custom_text:
                raise ValueError("自定义播报内容不能为空")
            if len(custom_text) > 1000:
                raise ValueError("自定义播报内容过长（最多 1000 字符）")
            lang = payload.get("language") or settings.languages[0]
            if lang not in LANGUAGES:
                raise ValueError("language must be one of en, zh, de, ja")
            return (Utterance(lang, custom_text, "custom", "custom"),)

        event = payload.get("event") or "welcome"
        if event not in EVENTS:
            raise ValueError("Unknown event: " + str(event))

        default_stop_id, default_stop_name = "alpha", "科隆"
        default_term_id, default_term_name = "beta", "杜塞尔多夫"
        if sample and (sample.flags & ACTIVE) and sample.route:
            cur_dest = sample.route[min(sample.stage, len(sample.route) - 1)].destination
            term_dest = sample.route[-1].destination
            default_stop_id = cur_dest.id
            default_stop_name = clean_stop_text(cur_dest.name) or cur_dest.id
            default_term_id = term_dest.id
            default_term_name = clean_stop_text(term_dest.name) or term_dest.id

        stop_id = str(payload.get("stop_id") or default_stop_id)
        stop_name = str(payload.get("stop_name") or stop_id)
        terminal_id = str(payload.get("terminal_id") or default_term_id)
        terminal_name = str(payload.get("terminal_name") or terminal_id)

        langs = payload.get("languages")
        if langs is not None:
            if isinstance(langs, str):
                langs = [langs]
            if not isinstance(langs, list) or not langs or any(l not in LANGUAGES for l in langs):
                raise ValueError("languages must be a non-empty list from en, zh, de, ja")
            sub_settings = replace(settings, languages=tuple(dict.fromkeys(langs)))
            scripts = Scripts(sub_settings)

        return scripts.render_preview(
            event=event,
            stop_id=stop_id,
            stop_name=stop_name,
            terminal_id=terminal_id,
            terminal_name=terminal_name,
        )

    def preview_payload(self, payload):
        messages = self.render_preview_messages(payload)
        with self.lock:
            library = self._library
            chime = self.settings.chime
            gap_ms = self.settings.gap_ms
        has_depart_beep = any(m.event == "depart" for m in messages)
        return {
            "chime_enabled": bool(chime.enabled and chime.volume > 0),
            "chime_gap_ms": chime.gap_ms,
            "gap_ms": gap_ms,
            "post_audio_url": "/api/audio/depart-beep" if has_depart_beep else None,
            "post_audio_gap_ms": DEPART_BEEP_GAP_MS if has_depart_beep else 0,
            "post_audio_label": f"起步提示音（{DEPART_BEEP_COUNT} 声）" if has_depart_beep else None,
            "utterances": [
                {**m.record(), "cached": library.is_cached(m)}
                for m in messages
            ],
        }

    def announce_on_pc(self, payload):
        if self.speaker is None:
            raise RuntimeError("当前未启用电脑端播放（--no-voice 或非 Windows 环境），请使用“本机试听”")
        messages = self.render_preview_messages(payload)
        first = messages[0]
        if first.event in SPECIAL_EVENT_NAMES:
            stop_name = SPECIAL_EVENT_NAMES[first.event]
        else:
            stop_name = str(payload.get("stop_name") or first.stop_id)
        self.speaker.put(messages)
        self.record_announcement(first.event, first.stop_id, stop_name, None, messages, source="manual_ui")
        return {"queued": True, "utterances": [m.record() for m in messages]}

    def stop_pc(self):
        if self.speaker is not None:
            self.speaker.cancel()
        return {"stopped": True}

    def trigger_prewarm(self):
        if self.speaker is None:
            raise RuntimeError("当前未启用语音播放器，无法执行预合成")
        with self.lock:
            sample = self._sample
            scripts = self.scripts
            settings = self.settings
        if sample and (sample.flags & ACTIVE) and sample.route:
            utterances = list(scripts.render_route(sample, include_approach=(self.threshold > 0), start_stage=sample.stage))
        else:
            utterances = []
            for event in ("welcome", "approach", "arrive", "next", "approach_terminal", "arrive_terminal"):
                utterances.extend(scripts.render_preview(event=event))
        utterances.extend(scripts.render_special_events())
        utterances = tuple(utterances)
        self.speaker.prewarm(utterances, force=True)
        return {"started": True, "total": len(utterances)}

    def chime_wav_bytes(self):
        with self.lock:
            library = self._library
            chime_vol = self.settings.chime.volume
            enabled = self.settings.chime.enabled
        if not enabled or chime_vol == 0:
            return None
        source = library.resolve_chime()
        if source is None:
            return None
        with tempfile.TemporaryDirectory(prefix="coach-web-chime-") as directory:
            out = Path(directory) / "chime.wav"
            apply_volume(source, out, chime_vol)
            return out.read_bytes()

    def depart_beep_wav_bytes(self):
        with self.lock:
            library = self._library
            volume = self.settings.volume
        if volume == 0:
            return None
        source = library.resolve_depart_beep()
        with tempfile.TemporaryDirectory(prefix="coach-web-beep-") as directory:
            out = Path(directory) / "depart-beep.wav"
            apply_volume(source, out, volume)
            return out.read_bytes()

    def synthesize_wav_bytes(self, language, text, rate_offset=0):
        if language not in LANGUAGES:
            raise ValueError("language must be one of en, zh, de, ja")
        text = str(text or "").strip()
        if not text:
            raise ValueError("text cannot be empty")
        if len(text) > 1000:
            raise ValueError("text is too long (max 1000 chars)")
        if rate_offset is None:
            rate_offset = 0
        if type(rate_offset) is bool or not isinstance(rate_offset, int) or not -50 <= rate_offset <= 100:
            raise ValueError("rate_offset must be an integer from -50 to 100")
        with self.lock:
            library = self._library
            volume = self.settings.volume
        utterance = Utterance(language, text, "preview", "preview", rate_offset=rate_offset)
        source = library.resolve(utterance)
        with tempfile.TemporaryDirectory(prefix="coach-web-wav-") as directory:
            out = Path(directory) / "utterance.wav"
            apply_volume(source, out, volume)
            return out.read_bytes()

    def list_voices(self, engine=None, refresh=False):
        with self.lock:
            target_engine = engine or self.settings.tts_engine
            if not refresh and target_engine in self._voice_cache:
                return self._voice_cache[target_engine]
        if target_engine == "edge":
            voices = edge_voices(LANGUAGES)
        elif target_engine == "sapi":
            raw = installed_voices() if os.name == "nt" else []
            voices = [
                {
                    "name": v["name"],
                    "culture": v["culture"],
                    "gender": "",
                    "language": v["culture"].split("-")[0].lower(),
                }
                for v in raw
            ]
        else:
            raise ValueError("Unknown engine: " + str(target_engine))
        with self.lock:
            self._voice_cache[target_engine] = voices
        return voices


class _CoachHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, runtime):
        self.runtime = runtime
        super().__init__(server_address, _CoachRequestHandler)


class _CoachRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _send_bytes(self, status, data, content_type):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 262144:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel_path):
        name = "index.html" if rel_path in ("", "/") else rel_path.lstrip("/")
        if "/" in name or "\\" in name or ".." in name:
            self._send_json(404, {"error": "Not found"})
            return
        file_path = WEB_DIR / name
        if not file_path.is_file():
            self._send_json(404, {"error": "Not found"})
            return
        mime = MIME_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
        self._send_bytes(200, file_path.read_bytes(), mime)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        runtime = self.server.runtime
        try:
            if path == "/api/state":
                self._send_json(200, runtime.snapshot())
            elif path == "/api/voices":
                qs = parse_qs(parsed.query)
                engine = qs.get("engine", [None])[0]
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                voices = runtime.list_voices(engine=engine, refresh=refresh)
                self._send_json(200, {"engine": engine or runtime.settings.tts_engine, "voices": voices})
            elif path == "/api/audio/chime":
                data = runtime.chime_wav_bytes()
                if data is None:
                    self._send_bytes(204, b"", "audio/wav")
                else:
                    self._send_bytes(200, data, "audio/wav")
            elif path == "/api/audio/depart-beep":
                data = runtime.depart_beep_wav_bytes()
                if data is None:
                    self._send_bytes(204, b"", "audio/wav")
                else:
                    self._send_bytes(200, data, "audio/wav")
            elif not path.startswith("/api/"):
                self._serve_static(path)
            else:
                self._send_json(404, {"error": "Unknown API endpoint"})
        except ValueError as error:
            self._send_json(400, {"error": str(error)})
        except Exception as error:
            self._send_json(500, {"error": str(error)})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        runtime = self.server.runtime
        try:
            body = self._read_json()
            if path == "/api/settings":
                self._send_json(200, runtime.apply_settings_patch(body))
            elif path == "/api/settings/save":
                self._send_json(200, runtime.save_settings())
            elif path == "/api/preview":
                self._send_json(200, runtime.preview_payload(body))
            elif path == "/api/announce":
                self._send_json(200, runtime.announce_on_pc(body))
            elif path == "/api/stop":
                self._send_json(200, runtime.stop_pc())
            elif path == "/api/prewarm":
                self._send_json(200, runtime.trigger_prewarm())
            elif path == "/api/audio/synthesize":
                data = runtime.synthesize_wav_bytes(
                    body.get("language"),
                    body.get("text"),
                    body.get("rate_offset", 0),
                )
                self._send_bytes(200, data, "audio/wav")
            else:
                self._send_json(404, {"error": "Unknown API endpoint"})
        except (ValueError, json.JSONDecodeError) as error:
            self._send_json(400, {"error": str(error)})
        except Exception as error:
            self._send_json(500, {"error": str(error)})


class CoachWebServer:
    """Lifecycle wrapper starting the LAN web console on a daemon thread."""

    def __init__(self, runtime, host="0.0.0.0", port=8765):
        self.runtime = runtime
        self.host = host
        self.server = _CoachHTTPServer((host, port), runtime)
        self.port = self.server.server_address[1]
        self.local_url, self.lan_urls = detect_lan_urls(host, self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
