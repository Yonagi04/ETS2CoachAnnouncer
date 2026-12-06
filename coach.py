"""Windows ETS2 coach sidecar with Edge Neural TTS, PA chime, caching and SAPI fallback."""
import argparse
import ctypes
from dataclasses import asdict, dataclass, replace
import json
import math
import os
from pathlib import Path
import struct
import sys
import time
from typing import NamedTuple
from speech import (APP_DIR, BUNDLE_DIR, DEFAULT_EDGE_VOICES, EVENTS, LANGUAGES, ROOT,
                    Scripts, Settings, Speaker, TTS_ENGINES, clean_stop_text,
                    edge_rate_for, edge_voices, export_plan, installed_voices,
                    parse_rate_value, sapi_rate_for)

HEADER = struct.Struct("<IIQQIIIIddddd96s256s32s32s")
LEG_WIRE = struct.Struct("<96s256s32s96s256s32sII")
MAX_STAGES = 128
WIRE = struct.Struct(HEADER.format + str(LEG_WIRE.size * MAX_STAGES) + "s")
MAGIC = 0x32534345
ACTIVE, DEPARTED, ARRIVED, PAUSED, COMPLETED = (1, 2, 4, 8, 16)
MAP_NAME = r"Local\ETS2CoachSidecarV2"
DEFAULT_MAP = "station-map-ets2-1.62.tsv"
DEFAULT_THRESHOLD = 5000

@dataclass(frozen=True)
class Stop:
    id: str
    name: str
    type: str

@dataclass(frozen=True)
class Leg:
    source: Stop
    destination: Stop
    flags: int = 0

@dataclass(frozen=True)
class Sample:
    session: int
    tick: int
    trip: int
    stage: int
    count: int
    flags: int
    speed: float
    nav: float
    scale: float
    x: float
    z: float
    stop: str
    name: str
    type: str
    market: str
    route: tuple = ()
    sequence: int = 0

class Announcement(NamedTuple):
    event: str
    name: str
    distance: object
    source: object
    stop_id: str
    stage: int

def announcement(s, event, distance=None, source=None):
    return Announcement(event, clean_stop_text(s.name) or s.stop.removeprefix("album.viewpoints.").replace("_", " "),
                        distance, source, s.stop, s.stage)

def decode_string(value):
    return value.split(b"\0", 1)[0].decode("utf-8", "replace")

def unpack(raw):
    if len(raw) != WIRE.size:
        return None
    seq, magic, *fields = HEADER.unpack_from(raw)
    if seq & 1 or magic != MAGIC:
        return None
    s = Sample(*fields[:-4], *(decode_string(v) for v in fields[-4:]))
    if s.count > MAX_STAGES or (s.count and s.stage >= s.count):
        return None
    route = []
    for i in range(s.count):
        *strings, flags, _ = LEG_WIRE.unpack_from(raw, HEADER.size + i * LEG_WIRE.size)
        strings = [decode_string(v) for v in strings]
        route.append(Leg(Stop(*strings[:3]), Stop(*strings[3:]), flags))
    return replace(s, route=tuple(route), sequence=seq)

class Reader:
    def __init__(self, map_name=MAP_NAME):
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenFileMappingW.argtypes = (w.DWORD, w.BOOL, w.LPCWSTR)
        k.OpenFileMappingW.restype = w.HANDLE
        k.MapViewOfFile.argtypes = (w.HANDLE, w.DWORD, w.DWORD, w.DWORD, ctypes.c_size_t)
        k.MapViewOfFile.restype = ctypes.c_void_p
        k.UnmapViewOfFile.argtypes = (ctypes.c_void_p,)
        k.UnmapViewOfFile.restype = w.BOOL
        k.CloseHandle.argtypes = (w.HANDLE,)
        k.CloseHandle.restype = w.BOOL
        k.GetTickCount64.argtypes = ()
        k.GetTickCount64.restype = ctypes.c_uint64
        self.k = k
        self.map_name = map_name
        self.h = self.p = None

    def close(self):
        if self.p:
            self.k.UnmapViewOfFile(self.p)
        if self.h:
            self.k.CloseHandle(self.h)
        self.h = self.p = None

    def read(self):
        if not self.p:
            self.h = self.k.OpenFileMappingW(4, False, self.map_name)
            if not self.h:
                return None
            self.p = self.k.MapViewOfFile(self.h, 4, 0, 0, WIRE.size)
            if not self.p:
                self.close()
                return None
        for _ in range(3):
            a = ctypes.string_at(self.p, WIRE.size)
            b = ctypes.string_at(self.p, WIRE.size)
            if a != b:
                continue
            s = unpack(a)
            if s is None and (int.from_bytes(a[:4], "little") & 1):
                continue
            if s is not None and 0 <= self.k.GetTickCount64() - s.tick <= 3000:
                return s
            self.close()
            break
        return None

class Stations:
    def __init__(self, path=None):
        self.points = {}
        if path is None:
            candidates = [Path.cwd()/DEFAULT_MAP, APP_DIR/DEFAULT_MAP, BUNDLE_DIR/DEFAULT_MAP]
            if os.getenv("LOCALAPPDATA"):
                candidates.append(Path(os.environ["LOCALAPPDATA"])/"CoachAnnouncer"/DEFAULT_MAP)
            path = next((p for p in candidates if p.is_file()), None)
        self.path = path
        if path is not None:
            with Path(path).open(encoding="utf-8-sig") as f:
                for line in f:
                    values = line.strip().split()
                    if len(values) != 4 or values[0] not in ("line","tourist","viewpoint"):
                        continue
                    kind, stop, x, z = values
                    try:
                        x, z = float(x), float(z)
                    except ValueError:
                        continue
                    if math.isfinite(x) and math.isfinite(z):
                        key = (kind,stop)
                        # Conflicting coordinates for the same ID are ambiguous.
                        self.points[key] = (x,z) if self.points.get(key,(x,z)) == (x,z) else None

    def lookup(self,s):
        if s.type in ("viewpoints", "viewpoint") or s.stop.startswith("album.viewpoints."):
            stop = s.stop.removeprefix("album.viewpoints.")
            return self.points.get(("viewpoint", stop))
        if s.type != "city":
            return None
        kind = {"quick_job":"line","company_job":"line","tourist_job":"tourist"}.get(s.market)
        point = self.points.get((kind,s.stop))
        if point is None and kind == "tourist" and (kind,s.stop) not in self.points:
            point = self.points.get(("line",s.stop))
        return point

class Announcer:
    def __init__(self, stations, threshold=DEFAULT_THRESHOLD, leg_gps=False):
        self.stations, self.threshold, self.leg_gps = stations, threshold, leg_gps
        self.key = None
        self.armed_stage = None
        self.armed = self.next_sent = self.approach_sent = self.outside = False
        self.cooldown = -1
        self.last_sample = None
        self.last_state = None
        self.trip = None
        self.arrivals = set()
        self.reset_motion()

    def reset_motion(self):
        self.moving = self.last_dist = self.last_pos = self.last_t = self.source = None
        self.inbound = 0

    def step(self,s):
        if not s:
            self.reset_motion()
            return []
        if s.flags & PAUSED:
            # Accepting a job or boarding passengers at the origin station often happens
            # while paused, and DEPARTED may already be set before the first unpaused frame.
            if not (s.flags & ACTIVE):
                self.armed_stage = None
            elif s.stop and 0 <= s.stage < s.count and not (s.flags & (DEPARTED | ARRIVED)):
                self.armed_stage = (s.session, s.stage, s.stop)
            self.reset_motion()
            return []
        stamp = (s.session,s.tick,s.sequence)
        if stamp == self.last_sample:
            return []
        self.last_sample = stamp
        trip = s.session, s.trip
        if trip != self.trip:
            self.trip = trip
            self.arrivals.clear()
        events = []
        previous = self.last_state
        # An empty bus_job may precede bus_job.completed in a later poll.
        # Keep the observed leg until completion, cancellation or a new trip.
        self.last_state = s if s.flags & ACTIVE else (previous if s.count else None)
        # Completed stages remain in the route even when current has advanced.
        # Only announce arrivals on a leg actually observed during this run.
        if previous and (previous.session, previous.trip) == trip and previous.flags & ACTIVE:
            token = previous.stage, previous.stop
            confirmed = (s.stage == previous.stage and s.stop == previous.stop and bool(s.flags & ARRIVED))
            target = previous
            if previous.stage < len(s.route):
                leg = s.route[previous.stage]
                if leg.destination.id == previous.stop and leg.flags & ARRIVED:
                    confirmed = True
                    target = replace(previous, name=leg.destination.name)
            if confirmed and previous.stop and not previous.flags & ARRIVED and token not in self.arrivals:
                self.arrivals.add(token)
                events.append(announcement(target, "arrive_terminal" if previous.stage == previous.count-1 else "arrive",
                                           source="sdk_completion" if s.flags & COMPLETED else "sdk_arrival"))
        if not s.flags & ACTIVE or not (s.stop and 0 <= s.stage < s.count):
            self.key = None
            self.armed_stage = None
            self.outside = False
            self.reset_motion()
            return events
        key = s.session,s.trip,s.stage,s.stop
        if key != self.key:
            advanced = bool(self.key and key[:2] == self.key[:2] and s.stage == self.key[2]+1)
            pre_departed = self.armed_stage == (s.session, s.stage, s.stop)
            self.armed = advanced or pre_departed or not (s.flags & DEPARTED)
            if s.flags & (DEPARTED | ARRIVED):
                self.armed_stage = None
            self.key = key
            self.next_sent = self.approach_sent = self.outside = False
            self.cooldown = -1
            self.reset_motion()
        if not s.flags & DEPARTED or s.flags & ARRIVED:
            if not s.flags & DEPARTED:
                self.armed=True
                self.armed_stage = (s.session, s.stage, s.stop)
            else:
                self.armed_stage = None
            self.reset_motion()
            return events
        self.armed_stage = None
        t = s.tick/1000
        if not math.isfinite(s.speed) or s.speed < 2 or t < self.cooldown:
            self.reset_motion()
            return events
        pos = (s.x,s.z) if math.isfinite(s.x) and math.isfinite(s.z) else None
        point = self.stations.lookup(s)
        scale = s.scale if math.isfinite(s.scale) and 1 <= s.scale <= 30 else None
        scaled = math.dist(point,pos)*scale if point and pos and scale else None
        terminal = s.stage == s.count-1
        if (terminal or self.leg_gps) and math.isfinite(s.nav) and s.nav > 0:
            dist = max(s.nav, scaled) if scaled is not None else s.nav
            source = ("terminal_gps" if terminal else "assumed_leg_gps",scale if scaled is not None else None)
        elif scaled is not None:
            dist,source = scaled,("station_radius",scale)
        else:
            dist,source = None,None
        if self.last_t is not None:
            dt = t-self.last_t
            if pos and self.last_pos and 0 < dt <= 1.5 and math.dist(pos,self.last_pos) > max(25,s.speed*dt*3+10):
                self.cooldown = t+3
                self.outside = False
                self.reset_motion()
                return events
            if dt <= 0 or dt > 1.5 or source != self.source:
                self.reset_motion()
        self.source = source
        if self.moving is None:
            self.moving=t
        if dist is not None and self.threshold > 0:
            if dist > self.threshold:
                self.outside=True
            drop = self.last_dist - dist if self.last_dist is not None else 0
            self.inbound = self.inbound+1 if 40 < dist <= self.threshold and self.outside and 0.15 < drop < max(100,s.speed*8) else 0
        self.last_dist,self.last_pos,self.last_t = dist,pos,t
        if not self.approach_sent and self.inbound >= 3 and t-self.moving >= 0.6:
            self.approach_sent=True
            return events + [announcement(s,"approach_terminal" if terminal else "approach",dist,source[0])]
        if self.armed and not self.next_sent and not self.approach_sent and t-self.moving>=1.5:
            self.next_sent=True
            return events + [announcement(s,"next",dist,source[0] if source else None)]
        return events

def demo():
    origin = Stop("origin", "始发站", "city")
    alpha, beta = Stop("alpha", "科隆", "city"), Stop("beta", "杜塞尔多夫", "city")
    route = (Leg(origin, alpha), Leg(alpha, beta))
    s=Sample(1,1000,1,0,2,ACTIVE,0,12000,10,800,0,"alpha","科隆","city","company_job",route)
    yield s
    for i in range(1,120):
        yield replace(s,tick=1000+i*200,flags=ACTIVE|DEPARTED,speed=25,x=800-i*5)
    route = (replace(route[0], flags=DEPARTED|ARRIVED), route[1])
    s=replace(s,tick=26000,stage=1,stop="beta",name="杜塞尔多夫",x=0,nav=7200,route=route)
    yield s
    for i in range(1,120):
        yield replace(s,tick=26000+i*200,flags=ACTIVE|DEPARTED,speed=25,nav=7200-i*50,x=i*5)
    yield replace(s,tick=51000,flags=ACTIVE|DEPARTED|ARRIVED,speed=0,nav=0,
                  route=(route[0], replace(route[1], flags=DEPARTED|ARRIVED)))

def route_text(s):
    if not s.route:
        return ""
    stops = [s.route[0].source] + [leg.destination for leg in s.route]
    return " → ".join(clean_stop_text(stop.name) or stop.id or "未知站点" for stop in stops)

def _normalize_argv(argv):
    result = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--rate" and i + 1 < len(argv) and argv[i + 1].startswith("-"):
            result.append(f"--rate={argv[i + 1]}")
            i += 2
            continue
        result.append(arg)
        i += 1
    return result

def _voice_summary(settings):
    parts = []
    for lang in settings.languages:
        if settings.tts_engine == "edge":
            voice = (settings.voices or {}).get(lang, "").strip() or DEFAULT_EDGE_VOICES[lang]
            rate = edge_rate_for(settings, lang)
        else:
            voice = (settings.sapi_voices or {}).get(lang, "").strip() or (settings.voices or {}).get(lang, "").strip() or "auto"
            rate = f"{sapi_rate_for(settings, lang):+d}"
        parts.append(f"{lang}={voice}({rate})")
    return " | ".join(parts)

def main(argv=None):
    # Redirected Windows output may otherwise use GBK, which cannot represent
    # all German/Japanese station names. Logs and CLI output consistently use UTF-8.
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,"reconfigure"): stream.reconfigure(encoding="utf-8",errors="replace")
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--demo",action="store_true")
    ap.add_argument("--no-voice",action="store_true")
    ap.add_argument("--config",type=Path,default=ROOT/"coach-settings.json")
    ap.add_argument("--engine",choices=TTS_ENGINES,help="TTS engine: edge (default) or sapi")
    ap.add_argument("--lang",choices=("all",)+LANGUAGES,help="all = en, zh, de, ja (default)")
    ap.add_argument("--voice",help="override voice for a single --lang")
    ap.add_argument("--rate",help="speech rate (-10..10 or -50%%..+100%%); applies to --lang when single language is chosen")
    ap.add_argument("--volume",type=int,help="playback gain 0-200 percent; default 120")
    ap.add_argument("--style",choices=("current","warm","concise","formal"),help="preview a script style")
    chime_group=ap.add_mutually_exclusive_group()
    chime_group.add_argument("--chime",action="store_true",help="enable broadcast chime before announcements")
    chime_group.add_argument("--no-chime",action="store_true",help="disable broadcast chime")
    ap.add_argument("--no-prewarm",action="store_true",help="disable background route voice pre-warming")
    ap.add_argument("--list-voices",action="store_true",help="list available voices for the active TTS engine")
    ap.add_argument("--preview",nargs="?",const="welcome",choices=EVENTS,
                    help="audition one announcement scenario immediately (default: welcome)")
    ap.add_argument("--text",help="custom text for --preview (requires a single --lang)")
    ap.add_argument("--stop",help="override stop ID or display name for --preview (default: alpha / 科隆)")
    ap.add_argument("--export-audio-plan",type=Path,help="export the demo's exact texts and WAV filenames, without playback")
    web_group=ap.add_mutually_exclusive_group()
    web_group.add_argument("--web",action="store_true",help="start the LAN web console server (enabled by default in live mode)")
    web_group.add_argument("--no-web",action="store_true",help="disable the LAN web console server")
    ap.add_argument("--web-only","--ui",dest="web_only",action="store_true",
                    help="start only the LAN web console UI without connecting to ETS2")
    ap.add_argument("--web-host",default="0.0.0.0",help="web console bind address (default: 0.0.0.0 for LAN access)")
    ap.add_argument("--web-port",type=int,default=8765,help="web console port (default: 8765)")
    ap.add_argument("--open",dest="open_browser",action="store_true",help="open the web console in the local browser")
    ap.add_argument("--map",type=Path)
    ap.add_argument("--threshold",type=int,default=DEFAULT_THRESHOLD,help="in-game metres; 0 disables approach")
    ap.add_argument("--assume-leg-gps",action="store_true",help="experimental: GPS is to the next stop on all legs")
    default_log = APP_DIR / "coach-events.jsonl" if getattr(sys, "frozen", False) else Path("coach-events.jsonl")
    ap.add_argument("--log",type=Path,default=default_log)
    args=ap.parse_args(_normalize_argv(sys.argv[1:] if argv is None else list(argv)))
    if not 0 <= args.threshold <= 100000:
        ap.error("threshold out of range")
    if not 0 <= args.web_port <= 65535:
        ap.error("web-port out of range")
    if args.text is not None and not args.preview:
        ap.error("--text requires --preview")
    try:
        config_path = args.config
        if (not config_path.is_file() and config_path.resolve() == (ROOT / "coach-settings.json").resolve()
                and (BUNDLE_DIR / "coach-settings.json").is_file()):
            bundled_cfg = BUNDLE_DIR / "coach-settings.json"
            try:
                config_path.write_bytes(bundled_cfg.read_bytes())
            except OSError:
                settings = replace(Settings.load(bundled_cfg),
                                   audio_dir=APP_DIR / "audio",
                                   names_file=APP_DIR / "station-names.json")
            else:
                settings = Settings.load(config_path)
        else:
            settings = Settings.load(config_path)
        if args.engine:
            settings=replace(settings,tts_engine=args.engine)
        if args.lang:
            settings=replace(settings,languages=LANGUAGES if args.lang=="all" else (args.lang,))
        if args.volume is not None: settings=replace(settings,volume=args.volume)
        if args.style: settings=replace(settings,style=args.style)
        if args.chime:
            settings=replace(settings,chime=replace(settings.chime,enabled=True))
        elif args.no_chime:
            settings=replace(settings,chime=replace(settings.chime,enabled=False))
        if args.no_prewarm:
            settings=replace(settings,prewarm=False)
        if args.rate is not None:
            raw_rate = int(args.rate) if args.rate.lstrip("+-").isdigit() else args.rate
            parsed_rate = parse_rate_value(raw_rate, "--rate")
            if len(settings.languages) == 1 and args.lang and args.lang != "all":
                settings=replace(settings,rates={**(settings.rates or {}),settings.languages[0]:parsed_rate})
            else:
                settings=replace(settings,rate=parsed_rate,rates={})
        if args.voice:
            if len(settings.languages)!=1: ap.error("--voice requires a single --lang; configure multilingual voices in coach-settings.json")
            if settings.tts_engine == "sapi":
                settings=replace(settings,sapi_voices={**(settings.sapi_voices or {}),settings.languages[0]:args.voice})
            else:
                settings=replace(settings,voices={**(settings.voices or {}),settings.languages[0]:args.voice})
        settings.validate()
        scripts=Scripts(settings)
    except (OSError,ValueError,TypeError) as error:
        ap.error(str(error))
    if args.list_voices:
        if settings.tts_engine == "edge":
            filter_langs = settings.languages if args.lang and args.lang != "all" else LANGUAGES
            try:
                voices = edge_voices(filter_langs)
            except RuntimeError as error:
                ap.error(str(error))
            current = {lang: ((settings.voices or {}).get(lang, "").strip() or DEFAULT_EDGE_VOICES[lang])
                       for lang in LANGUAGES}
            for voice in voices:
                mark = "  [当前]" if current.get(voice["language"]) == voice["name"] else ""
                print(f"{voice['language']:2s}  {voice['culture']:10s}  {voice['gender']:6s}  {voice['name']}{mark}")
            return
        if os.name!="nt": ap.error("--list-voices --engine sapi needs Windows")
        for voice in installed_voices(): print(voice["culture"],voice["name"])
        return
    if args.preview:
        try:
            stop_id = args.stop if args.stop else "alpha"
            stop_name = args.stop if args.stop else "科隆"
            messages = scripts.render_preview(event=args.preview, stop_id=stop_id,
                                              stop_name=stop_name, custom_text=args.text)
        except ValueError as error:
            ap.error(str(error))
        chime_desc = f"开({settings.chime.volume}%)" if settings.chime.enabled and settings.chime.volume > 0 else "关"
        print(f"试听场景：{args.preview}；引擎：{settings.tts_engine}（回退：{settings.fallback_engine}）；"
              f"音量：{settings.volume}%；提示音：{chime_desc}；文案：{settings.style}",flush=True)
        print("音色/语速："+_voice_summary(settings),flush=True)
        for message in messages:
            print(f"[{message.language}] {message.text}",flush=True)
        if not args.no_voice:
            if os.name!="nt":
                ap.error("playback needs Windows; use --no-voice here")
            speaker = Speaker(settings, synchronous=True)
            try:
                speaker.put(messages)
            except KeyboardInterrupt:
                speaker.cancel()
            finally:
                speaker.close()
        return
    if args.export_audio_plan:
        stations=Stations()
        stations.points["line","alpha"]=(0,0)
        brain=Announcer(stations,args.threshold,args.assume_leg_gps)
        messages=[message for s in demo() for event in brain.step(s) for message in scripts.render(event,s)]
        export_plan(args.export_audio_plan,messages)
        print("录音生成清单：",args.export_audio_plan,flush=True)
        return
    if args.web_only:
        from webui import CoachRuntime, CoachWebServer
        stations=Stations(args.map)
        speaker=None if args.no_voice or os.name!="nt" else Speaker(settings,synchronous=False)
        if speaker and settings.prewarm:
            speaker.prewarm(scripts.render_special_events())
        runtime=CoachRuntime(settings,scripts,speaker=speaker,stations=stations,
                             config_path=args.config,mode="web_only",threshold=args.threshold)
        web_server=None
        try:
            web_server=CoachWebServer(runtime,host=args.web_host,port=args.web_port).start()
            print("控制台 UI 已启动（独立模式）：",flush=True)
            print("  本机访问："+web_server.local_url,flush=True)
            for url in web_server.lan_urls:
                print("  局域网访问（手机/平板）："+url,flush=True)
            print("按 Ctrl+C 退出。",flush=True)
            if args.open_browser:
                import webbrowser
                webbrowser.open(web_server.local_url)
            while True:
                time.sleep(0.5)
        except OSError as error:
            ap.error(f"无法启动控制台服务器（{args.web_host}:{args.web_port}）：{error}")
        except KeyboardInterrupt:
            pass
        finally:
            if web_server: web_server.close()
            if speaker: speaker.close()
        return
    if not args.demo and os.name!="nt":
        ap.error("live mode needs Windows x64; use --demo --no-voice or --web-only here")
    stations=Stations(args.map)
    if args.demo:
        stations.points["line","alpha"]=(0,0)
    brain=Announcer(stations,args.threshold,args.assume_leg_gps)
    chime_desc = f"开({settings.chime.volume}%)" if settings.chime.enabled and settings.chime.volume > 0 else "关"
    prewarm_desc = "开" if settings.prewarm else "关"
    print("遥测协议：V2（请同时更新 ETS2CoachSidecar.dll 和 coach.py）",flush=True)
    print("站点坐标表："+str(stations.path or "未找到（中途站到站前预告不可用，到站/出发播报仍可用）"),flush=True)
    print("播报顺序："+" → ".join(settings.languages)
          +f"；引擎：{settings.tts_engine}（回退：{settings.fallback_engine}）"
          +f"；音量：{settings.volume}%；提示音：{chime_desc}；预合成：{prewarm_desc}；文案：{settings.style}",flush=True)
    print("音色/语速："+_voice_summary(settings),flush=True)
    reader=None if args.demo else Reader()
    speaker=None if args.no_voice or os.name!="nt" else Speaker(settings,args.demo)
    if not args.demo and speaker and settings.prewarm:
        speaker.prewarm(scripts.render_special_events())
    runtime=None
    web_server=None
    start_web = (not args.no_web) and (args.web or not args.demo)
    if start_web:
        from webui import CoachRuntime, CoachWebServer
        runtime=CoachRuntime(settings,scripts,speaker=speaker,stations=stations,
                             config_path=args.config,mode="demo" if args.demo else "live",
                             threshold=args.threshold)
        try:
            web_server=CoachWebServer(runtime,host=args.web_host,port=args.web_port).start()
            print("控制台 UI 已启动：",flush=True)
            print("  本机访问："+web_server.local_url,flush=True)
            for url in web_server.lan_urls:
                print("  局域网访问（手机/平板）："+url,flush=True)
            if args.open_browser:
                import webbrowser
                webbrowser.open(web_server.local_url)
        except OSError as error:
            print(f"控制台 UI 启动失败（端口 {args.web_port} 可能被占用，可用 --web-port 更换）：{error}",flush=True)
    last_status=None
    last_route=None
    missing_targets=set()
    try:
        with args.log.open("a",encoding="utf-8") as log:
            def process(s):
                nonlocal last_status,last_route
                cur_settings = runtime.settings if runtime else settings
                cur_scripts = runtime.scripts if runtime else scripts
                if runtime:
                    runtime.update_sample(s)
                if s and s.flags & ACTIVE:
                    route_key=(s.session,s.trip,route_text(s))
                    if route_key != last_route:
                        last_route=route_key
                        print("线路："+route_text(s),flush=True)
                        log.write(json.dumps({"event":"route","session":s.session,"trip":s.trip,
                                              "stages":[asdict(leg) for leg in s.route]},ensure_ascii=False)+"\n")
                        log.flush()
                        if speaker and cur_settings.prewarm:
                            planned = cur_scripts.render_route(s, include_approach=(args.threshold > 0), start_stage=s.stage) + cur_scripts.render_special_events()
                            speaker.prewarm(planned)
                    target=(s.session,s.trip,s.stage,s.stop)
                    if s.stage < s.count-1 and stations.lookup(s) is None and target not in missing_targets:
                        missing_targets.add(target)
                        print("途经站缺少坐标："+(s.name or s.stop)+"；到站前预告不可用，到站/出发播报仍可用。可用 --map 指定坐标表。",flush=True)
                status=("等待 V2 遥测桥 / 恢复游戏",) if s is None else (
                    ("等待客运任务",) if not s.flags & ACTIVE else
                    (s.stage+1,s.count,s.stop,s.name,"暂停" if s.flags&PAUSED else
                     ("已到站" if s.flags&ARRIVED else "行驶中" if s.flags&DEPARTED else "待发车"),
                     "有坐标" if stations.lookup(s) else "无坐标"))
                if status != last_status:
                    print(*status,flush=True)
                    last_status=status
                    if speaker and (s is None or s.flags&PAUSED or not s.flags&ACTIVE):
                        speaker.cancel()
                for event in brain.step(s):
                    messages=cur_scripts.render(event,s)
                    for message in messages:
                        print(f"[{message.language}] {message.text}",flush=True)
                    log.write(json.dumps({"event":event.event,"stop_id":event.stop_id,"stop_name":event.name,"stage":event.stage,
                        "session":s.session,"trip":s.trip,
                        "threshold_m":args.threshold,"distance_m":None if event.distance is None else round(event.distance,1),
                        "distance_source":event.source,"utterances":[message.record() for message in messages],
                        "volume":cur_settings.volume,"style":cur_settings.style,"tts_engine":cur_settings.tts_engine,
                        "time":time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                        ensure_ascii=False)+"\n")
                    log.flush()
                    if runtime:
                        runtime.record_announcement(event.event,event.stop_id,event.name,event.stage,messages,
                                                    source="telemetry",distance=event.distance)
                    if speaker: speaker.put(messages)
            if args.demo:
                for sample in demo(): process(sample)
            else:
                while True:
                    process(reader.read())
                    time.sleep(.15)
    except KeyboardInterrupt:
        pass
    finally:
        if web_server: web_server.close()
        if reader: reader.close()
        if speaker: speaker.close()

if __name__=="__main__":
    main()
