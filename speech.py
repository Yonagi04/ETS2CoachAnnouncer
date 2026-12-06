"""Ordered multilingual announcements, Edge TTS / SAPI synthesis, PA chime and WAV caching."""
import asyncio
import base64
from array import array
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave

BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
ROOT = APP_DIR


def resource_path(name):
    """Prefer a user-editable file next to the app, falling back to bundled assets."""
    external = APP_DIR / name
    if external.exists():
        return external
    bundled = BUNDLE_DIR / name
    if bundled.exists():
        return bundled
    return external
LANGUAGES = ("en", "zh", "de", "ja")
LANGUAGE_NAMES = {"en": "English", "zh": "中文", "de": "Deutsch", "ja": "日本語"}
ROUTE_EVENTS = ("welcome", "next", "approach", "arrive", "approach_terminal", "arrive_terminal")
SPECIAL_EVENTS = ("depart", "refuel")
EVENTS = ROUTE_EVENTS + SPECIAL_EVENTS
EVENT_RATE_OFFSETS = {"depart": 20}
DEPART_BEEP_COUNT = 7
DEPART_BEEP_GAP_MS = 120
DEPART_BEEP_FREQ_HZ = 640.0
DEPART_BEEP_DURATION_S = 5.0
DEPART_BEEP_CACHE_NAME = "depart-beep-7-v3.wav"
TTS_ENGINES = ("edge", "sapi")
FALLBACK_ENGINES = ("none", "sapi")
DEFAULT_PREWARM_WORKERS = 4
MAX_SYNTH_WORKERS = 8
DEFAULT_EDGE_VOICES = {
    "en": "en-GB-SoniaNeural",
    "zh": "zh-CN-XiaoxiaoNeural",
    "de": "de-DE-TanjaNeural",
    "ja": "ja-JP-NanamiNeural",
}
RATE_PERCENT_RE = re.compile(r"^([+-]?)(\d+)%$")
VIEWPOINT_PREFIX = "album.viewpoints."
_HTML_BREAK_RE = re.compile(r"\s*(?:<br\s*/?>|\r|\n)+\s*", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"\s+")


def clean_stop_text(text):
    """Normalize game-supplied stop display names (strip <br> tags and excess whitespace)."""
    if not text:
        return ""
    cleaned = _HTML_BREAK_RE.sub(" ", str(text))
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def _name_lookup_keys(text):
    cleaned = clean_stop_text(text).casefold()
    if not cleaned:
        return ()
    keys = [cleaned]
    if cleaned.startswith("the "):
        keys.append(cleaned[4:])
    expanded = []
    for item in keys:
        expanded.append(item)
        if "centre" in item:
            expanded.append(item.replace("centre", "center"))
        elif "center" in item:
            expanded.append(item.replace("center", "centre"))
    return tuple(dict.fromkeys(expanded))


def _safe_print(*args):
    text = " ".join(str(arg) for arg in args)
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(encoding, errors="replace").decode(encoding, errors="replace"), flush=True)


def load_json(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def parse_rate_value(value, name="rate"):
    """Validate an integer SAPI rate (-10..10) or Edge percentage string (-50%..+100%)."""
    if type(value) is int:
        if -10 <= value <= 10:
            return value
        raise ValueError(f"{name} must be an integer from -10 to 10 or a percentage from -50% to +100%")
    if isinstance(value, str):
        match = RATE_PERCENT_RE.fullmatch(value.strip())
        if match:
            sign, digits = match.groups()
            pct = -int(digits) if sign == "-" else int(digits)
            if -50 <= pct <= 100:
                return f"{pct:+d}%"
        raise ValueError(f"{name} must be an integer from -10 to 10 or a percentage from -50% to +100%")
    raise ValueError(f"{name} must be an integer from -10 to 10 or a percentage from -50% to +100%")


def normalize_edge_rate(value):
    parsed = parse_rate_value(value)
    if isinstance(parsed, int):
        return f"{parsed * 5:+d}%"
    return parsed


def normalize_sapi_rate(value):
    parsed = parse_rate_value(value)
    if isinstance(parsed, int):
        return parsed
    pct = int(parsed[:-1])
    return max(-10, min(10, round(pct / 5)))


def edge_rate_for(settings, language, rate_offset=0):
    raw = (settings.rates or {}).get(language, settings.rate)
    base = normalize_edge_rate(raw)
    if not rate_offset:
        return base
    pct = max(-50, min(100, int(base[:-1]) + int(rate_offset)))
    return f"{pct:+d}%"


def sapi_rate_for(settings, language, rate_offset=0):
    raw = (settings.rates or {}).get(language, settings.rate)
    base = normalize_sapi_rate(raw)
    if not rate_offset:
        return base
    return max(-10, min(10, base + round(int(rate_offset) / 5)))


@dataclass(frozen=True)
class ChimeSettings:
    enabled: bool = True
    volume: int = 75
    gap_ms: int = 220
    file: object = None

    def validate(self):
        if type(self.enabled) is not bool:
            raise ValueError("chime.enabled must be a boolean")
        if type(self.volume) is not int or not 0 <= self.volume <= 200:
            raise ValueError("chime.volume must be an integer from 0 to 200")
        if type(self.gap_ms) is not int or not 0 <= self.gap_ms <= 5000:
            raise ValueError("chime.gap_ms must be an integer from 0 to 5000")
        if self.file is not None and not isinstance(self.file, Path):
            raise ValueError("chime.file must be a path string or null")


@dataclass(frozen=True)
class Settings:
    languages: tuple = LANGUAGES
    tts_engine: str = "edge"
    fallback_engine: str = "sapi"
    volume: int = 120
    rate: int = -1
    rates: object = None
    gap_ms: int = 350
    style: str = "formal"
    voices: object = None
    sapi_voices: object = None
    chime: ChimeSettings = ChimeSettings()
    prewarm: bool = True
    audio_dir: Path = ROOT / "audio"
    names_file: Path = ROOT / "station-names.json"

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        values = load_json(path)
        unknown = set(values) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError("Unknown speech settings: " + ", ".join(sorted(unknown)))
        for name in ("audio_dir", "names_file"):
            if name in values:
                values[name] = path.parent / values[name]
        if "languages" in values:
            values["languages"] = tuple(values["languages"])
        if "fallback_engine" in values and values["fallback_engine"] is None:
            values["fallback_engine"] = "none"
        if "chime" in values:
            raw_chime = values["chime"]
            if type(raw_chime) is bool:
                values["chime"] = ChimeSettings(enabled=raw_chime)
            elif isinstance(raw_chime, dict):
                unknown_chime = set(raw_chime) - set(ChimeSettings.__dataclass_fields__)
                if unknown_chime:
                    raise ValueError("Unknown chime settings: " + ", ".join(sorted(unknown_chime)))
                chime_values = dict(raw_chime)
                if "file" in chime_values and chime_values["file"] is not None:
                    if not isinstance(chime_values["file"], str) or not chime_values["file"].strip():
                        raise ValueError("chime.file must be a non-empty path string or null")
                    chime_values["file"] = path.parent / chime_values["file"]
                values["chime"] = ChimeSettings(**chime_values)
            else:
                raise ValueError("chime must be an object or boolean")
        settings = cls(**values)
        settings.validate()
        return settings

    def validate(self):
        if not self.languages or len(set(self.languages)) != len(self.languages) or any(l not in LANGUAGES for l in self.languages):
            raise ValueError("languages must contain distinct values from en, zh, de, ja")
        if self.tts_engine not in TTS_ENGINES:
            raise ValueError("tts_engine must be one of: " + ", ".join(TTS_ENGINES))
        if self.fallback_engine not in FALLBACK_ENGINES:
            raise ValueError("fallback_engine must be one of: " + ", ".join(FALLBACK_ENGINES))
        for value, low, high, name in ((self.volume, 0, 200, "volume"), (self.gap_ms, 0, 5000, "gap_ms")):
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be an integer from {low} to {high}")
        parse_rate_value(self.rate, "rate")
        if self.rates is not None:
            if not isinstance(self.rates, dict) or any(k not in LANGUAGES for k in self.rates):
                raise ValueError("rates must map language codes (en, zh, de, ja) to rate values")
            for lang, value in self.rates.items():
                parse_rate_value(value, f"rates.{lang}")
        for field_name, mapping in (("voices", self.voices), ("sapi_voices", self.sapi_voices)):
            if mapping is not None and (not isinstance(mapping, dict) or
                    any(k not in LANGUAGES or not isinstance(v, str) for k, v in mapping.items())):
                raise ValueError(f"{field_name} must map language codes to voice names")
        if not isinstance(self.chime, ChimeSettings):
            raise ValueError("chime must be a ChimeSettings instance")
        self.chime.validate()
        if type(self.prewarm) is not bool:
            raise ValueError("prewarm must be a boolean")

    def to_dict(self, base_dir=None):
        def rel(path):
            if path is None:
                return None
            p = Path(path)
            if base_dir is not None:
                try:
                    return p.resolve().relative_to(Path(base_dir).resolve()).as_posix()
                except ValueError:
                    pass
            return str(p)

        return {
            "languages": list(self.languages),
            "tts_engine": self.tts_engine,
            "fallback_engine": self.fallback_engine,
            "volume": self.volume,
            "rate": self.rate,
            "rates": dict(self.rates) if self.rates else {},
            "gap_ms": self.gap_ms,
            "style": self.style,
            "voices": dict(self.voices) if self.voices else {},
            "sapi_voices": dict(self.sapi_voices) if self.sapi_voices else {},
            "chime": {
                "enabled": self.chime.enabled,
                "volume": self.chime.volume,
                "gap_ms": self.chime.gap_ms,
                "file": rel(self.chime.file),
            },
            "prewarm": self.prewarm,
            "audio_dir": rel(self.audio_dir),
            "names_file": rel(self.names_file),
        }

    def save(self, path):
        self.validate()
        target = Path(path).resolve()
        payload = json.dumps(self.to_dict(base_dir=target.parent), ensure_ascii=False, indent=2) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, suffix=".json", delete=False) as pending:
            pending_path = Path(pending.name)
            pending.write(payload)
        try:
            pending_path.replace(target)
        finally:
            pending_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Utterance:
    language: str
    text: str
    event: str
    stop_id: str
    rate_offset: int = 0

    @property
    def audio_file(self):
        digest = hashlib.sha256((self.language + "\n" + self.text).encode("utf-8")).hexdigest()
        return f"{self.language}/{digest}.wav"

    def record(self):
        data = {"language": self.language, "text": self.text, "event": self.event,
                "stop_id": self.stop_id, "audio_file": self.audio_file}
        if self.rate_offset:
            data["rate_offset"] = self.rate_offset
        return data


class Scripts:
    def __init__(self, settings):
        self.settings = settings
        self.styles = load_json(resource_path("announcements.json"))
        if settings.style not in self.styles:
            raise ValueError("Unknown script style: " + settings.style)
        names_path = settings.names_file
        if not names_path.is_file() and (BUNDLE_DIR / names_path.name).is_file():
            names_path = BUNDLE_DIR / names_path.name
        self.names = load_json(names_path) if names_path.is_file() else {}
        if not isinstance(self.names, dict) or any(not isinstance(names, dict) or
                any(lang not in LANGUAGES or not isinstance(text, str) for lang, text in names.items())
                for names in self.names.values()):
            raise ValueError("Station names must map stop IDs to language/text dictionaries")
        self._names_lower = {}
        self._names_by_text = {}
        for sid, entry in self.names.items():
            lower_sid = sid.strip().lower()
            if lower_sid and lower_sid not in self._names_lower:
                self._names_lower[lower_sid] = entry
            for text in entry.values():
                for key in _name_lookup_keys(text):
                    if key not in self._names_by_text:
                        self._names_by_text[key] = entry
                    elif self._names_by_text[key] is not None and self._names_by_text[key] != entry:
                        self._names_by_text[key] = None

    def _lookup_entry(self, stop_id, fallback=None):
        sid = (stop_id or "").strip()
        if sid:
            entry = self.names.get(sid)
            if entry is not None:
                return entry
            low = sid.lower()
            entry = self._names_lower.get(low)
            if entry is not None:
                return entry
            if low.startswith(VIEWPOINT_PREFIX):
                entry = self._names_lower.get(low[len(VIEWPOINT_PREFIX):])
                if entry is not None:
                    return entry
            else:
                entry = self._names_lower.get(VIEWPOINT_PREFIX + low)
                if entry is not None:
                    return entry
        for key in _name_lookup_keys(fallback):
            entry = self._names_by_text.get(key)
            if entry is not None:
                return entry
        return None

    def station(self, stop_id, language, fallback):
        entry = self._lookup_entry(stop_id, fallback)
        if entry:
            localized = entry.get(language)
            if localized:
                return localized
        cleaned = clean_stop_text(fallback)
        if cleaned:
            return cleaned
        sid = (stop_id or "").strip()
        if sid.lower().startswith(VIEWPOINT_PREFIX):
            sid = sid[len(VIEWPOINT_PREFIX):]
        return sid.replace("_", " ")

    def render(self, event, sample):
        kind = event.event
        terminal = sample.route[-1].destination if sample.route else None
        if kind == "next" and event.stage == 0 and terminal and self.settings.style != "current":
            kind = "welcome"
        result = []
        for language in self.settings.languages:
            name = self.station(event.stop_id, language, event.name)
            terminal_name = self.station(terminal.id, language, terminal.name) if terminal else name
            text = self.styles[self.settings.style][language][kind].format(name=name, terminal=terminal_name)
            result.append(Utterance(language, text, kind, event.stop_id))
        return tuple(result)

    def render_route(self, sample, include_approach=True, start_stage=0):
        """Return ordered unique utterances covering remaining stops of a trip."""
        if not sample or not sample.route:
            return ()
        terminal = sample.route[-1].destination
        terminal_fallback = clean_stop_text(terminal.name) or terminal.id.removeprefix(VIEWPOINT_PREFIX).replace("_", " ")
        seen = set()
        result = []
        for stage in range(max(0, start_stage), len(sample.route)):
            stop = sample.route[stage].destination
            stop_fallback = clean_stop_text(stop.name) or stop.id.removeprefix(VIEWPOINT_PREFIX).replace("_", " ")
            is_terminal = (stage == len(sample.route) - 1)
            kinds = ["welcome" if stage == 0 and self.settings.style != "current" else "next"]
            if include_approach:
                kinds.append("approach_terminal" if is_terminal else "approach")
            kinds.append("arrive_terminal" if is_terminal else "arrive")
            for kind in kinds:
                for language in self.settings.languages:
                    name = self.station(stop.id, language, stop_fallback)
                    terminal_name = self.station(terminal.id, language, terminal_fallback)
                    text = self.styles[self.settings.style][language][kind].format(name=name, terminal=terminal_name)
                    utterance = Utterance(language, text, kind, stop.id)
                    key = (utterance.language, utterance.text)
                    if key not in seen:
                        seen.add(key)
                        result.append(utterance)
        return tuple(result)

    def render_special_events(self):
        """Return ordered utterances for built-in driver alerts (depart & refuel)."""
        result = []
        for event in SPECIAL_EVENTS:
            result.extend(self.render_preview(event=event))
        return tuple(result)

    def render_preview(self, event="welcome", stop_id="alpha", stop_name="科隆",
                       terminal_id="beta", terminal_name="杜塞尔多夫", custom_text=None):
        if event not in EVENTS:
            raise ValueError("Unknown preview event: " + str(event))
        rate_offset = EVENT_RATE_OFFSETS.get(event, 0)
        if custom_text is not None:
            if len(self.settings.languages) != 1:
                raise ValueError("--text requires a single --lang")
            return (Utterance(self.settings.languages[0], custom_text, event, stop_id, rate_offset=rate_offset),)
        if event in SPECIAL_EVENTS:
            result = []
            for language in self.settings.languages:
                text = self.styles[self.settings.style][language][event]
                result.append(Utterance(language, text, event, event, rate_offset=rate_offset))
            return tuple(result)
        use_terminal = event in ("approach_terminal", "arrive_terminal")
        active_id = terminal_id if use_terminal else stop_id
        active_name = terminal_name if use_terminal else stop_name
        result = []
        for language in self.settings.languages:
            name = self.station(active_id, language, active_name)
            terminal = self.station(terminal_id, language, terminal_name)
            text = self.styles[self.settings.style][language][event].format(name=name, terminal=terminal)
            result.append(Utterance(language, text, event, active_id, rate_offset=rate_offset))
        return tuple(result)


VOICE_LIST_PS = """$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Speech
$s=New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    @($s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object {
        @{name=$_.VoiceInfo.Name; culture=$_.VoiceInfo.Culture.Name}
    }) | ConvertTo-Json -Compress
} finally { $s.Dispose() }
"""
SYNTH_PS = """$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Speech
$s=New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $s.SelectVoice($env:COACH_VOICE)
    $s.Volume=100; $s.Rate=[int]$env:COACH_RATE
    $format=[System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(24000,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $s.SetOutputToWaveFile($env:COACH_WAV,$format)
    $phrase=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:COACH_PHRASE))
    $s.Speak($phrase)
} finally { $s.Dispose() }
"""


def powershell(script, **kwargs):
    # PowerShell's JSON output must preserve non-ASCII voice names.
    script = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n" + script
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
               base64.b64encode(script.encode("utf-16le")).decode("ascii")]
    return subprocess.run(command, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)


def installed_voices():
    result = powershell(VOICE_LIST_PS, capture_output=True, encoding="utf-8", timeout=20)
    voices = json.loads(result.stdout or "[]")
    return [voices] if isinstance(voices, dict) else voices


def edge_voices(languages=None):
    try:
        import edge_tts
    except ImportError as error:
        raise RuntimeError("未安装 edge-tts，请先运行：py -3 -m pip install edge-tts") from error
    try:
        raw = asyncio.run(edge_tts.list_voices())
    except Exception as error:
        raise RuntimeError(f"获取 Edge TTS 音色列表失败：{error}") from error
    allowed = set(languages) if languages else None
    lang_order = {lang: idx for idx, lang in enumerate(LANGUAGES)}
    voices = []
    for item in raw:
        culture = item.get("Locale", "")
        lang = culture.split("-")[0].lower()
        if allowed is not None and lang not in allowed:
            continue
        voices.append({
            "name": item["ShortName"],
            "culture": culture,
            "gender": item.get("Gender", ""),
            "language": lang,
        })
    voices.sort(key=lambda v: (lang_order.get(v["language"], 99), v["culture"], v["name"]))
    return voices


def decode_audio_to_pcm16_wav(source, destination):
    """Decode MP3/compressed audio into 16-bit PCM WAV using soundfile or ffmpeg."""
    source, destination = Path(source), Path(destination)
    soundfile_error = None
    try:
        import soundfile as sf
        data, samplerate = sf.read(str(source), dtype="int16", always_2d=False)
        sf.write(str(destination), data, samplerate, subtype="PCM_16", format="WAV")
        pcm16(destination)
        return destination
    except ImportError as error:
        soundfile_error = error
    except Exception as error:
        soundfile_error = error
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(source),
             "-ac", "1", "-ar", "24000", "-sample_fmt", "s16", str(destination)],
            check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30,
        )
        pcm16(destination)
        return destination
    raise RuntimeError(
        f"无法解码 Edge TTS 音频（请安装 soundfile 或 ffmpeg）：{soundfile_error}"
    )


def synthesize_edge(text, voice, rate, destination):
    """Synthesize text via Microsoft Edge Neural TTS and save as 16-bit PCM WAV."""
    try:
        import edge_tts
    except ImportError as error:
        raise RuntimeError("未安装 edge-tts，请先运行：py -3 -m pip install edge-tts") from error
    destination = Path(destination)
    with tempfile.TemporaryDirectory(prefix="coach-edge-") as directory:
        mp3_path = Path(directory) / "speech.mp3"
        try:
            communicate = edge_tts.Communicate(
                text, voice=voice, rate=rate,
                connect_timeout=10, receive_timeout=45, max_retries=2, retry_delay=0.8,
            )
            asyncio.run(communicate.save(str(mp3_path)))
        except Exception as error:
            raise RuntimeError(f"Edge TTS 合成失败（{voice}）：{error}") from error
        if not mp3_path.is_file() or mp3_path.stat().st_size == 0:
            raise RuntimeError(f"Edge TTS 返回空音频（{voice}）")
        decode_audio_to_pcm16_wav(mp3_path, destination)
    return destination


def generate_chime_wav(destination, samplerate=24000):
    """Synthesize a soft two-tone European coach PA chime (E5 -> C5) as 16-bit PCM WAV."""
    destination = Path(destination)
    duration = 1.15
    total = int(samplerate * duration)
    notes = (
        (0.00, 659.25, 4.2, 0.92),  # E5
        (0.28, 523.25, 3.0, 1.00),  # C5
    )
    attack = 0.012
    tail = 0.04
    raw = [0.0] * total
    peak = 0.0
    two_pi = 2.0 * math.pi
    for i in range(total):
        t = i / samplerate
        sample = 0.0
        for start, freq, decay, weight in notes:
            tau = t - start
            if tau < 0.0:
                continue
            env = 0.5 * (1.0 - math.cos(math.pi * tau / attack)) if tau < attack else 1.0
            value = (
                0.74 * math.sin(two_pi * freq * tau) * math.exp(-tau * decay)
                + 0.18 * math.sin(two_pi * 2.0 * freq * tau) * math.exp(-tau * decay * 2.2)
                + 0.06 * math.sin(two_pi * 3.0 * freq * tau) * math.exp(-tau * decay * 3.8)
                + 0.06 * math.sin(two_pi * 0.5 * freq * tau) * math.exp(-tau * decay * 1.4)
            )
            sample += weight * env * value
        if t > duration - tail:
            rem = max(0.0, (duration - t) / tail)
            sample *= 0.5 * (1.0 - math.cos(math.pi * rem))
        raw[i] = sample
        mag = abs(sample)
        if mag > peak:
            peak = mag
    scale = (0.55 * 32767.0) / peak if peak > 0 else 0.0
    samples = array("h", (max(-32768, min(32767, round(v * scale))) for v in raw))
    if sys.byteorder != "little":
        samples.byteswap()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".wav", delete=False) as pending:
        pending_path = Path(pending.name)
    try:
        with wave.open(str(pending_path), "wb") as output:
            output.setparams((1, 2, samplerate, 0, "NONE", "not compressed"))
            output.writeframes(samples.tobytes())
        pcm16(pending_path)
        pending_path.replace(destination)
    finally:
        pending_path.unlink(missing_ok=True)
    return destination


def generate_depart_beep_wav(destination, samplerate=24000, count=DEPART_BEEP_COUNT, freq=DEPART_BEEP_FREQ_HZ):
    """Synthesize departure alert beeps (7 'du' tones totaling 5.0s) as 16-bit PCM WAV."""
    destination = Path(destination)
    if count < 1:
        raise ValueError("count must be at least 1")
    beep_dur = 0.45
    gap_dur = 0.30
    period = beep_dur + gap_dur
    ramp = 0.012
    tail = 0.05
    duration = (count - 1) * period + beep_dur + tail
    total = int(samplerate * duration)
    raw = [0.0] * total
    peak = 0.0
    two_pi = 2.0 * math.pi
    for beep_idx in range(count):
        start_t = beep_idx * period
        start_i = int(start_t * samplerate)
        end_i = min(total, int((start_t + beep_dur) * samplerate))
        for i in range(start_i, end_i):
            tau = (i / samplerate) - start_t
            rem = beep_dur - tau
            if tau < ramp:
                env = 0.5 * (1.0 - math.cos(math.pi * tau / ramp))
            elif rem < ramp:
                env = 0.5 * (1.0 - math.cos(math.pi * max(0.0, rem) / ramp))
            else:
                env = 1.0
            sample = env * (
                0.90 * math.sin(two_pi * freq * tau)
                + 0.08 * math.sin(two_pi * 2.0 * freq * tau)
                + 0.02 * math.sin(two_pi * 3.0 * freq * tau)
            )
            raw[i] = sample
            mag = abs(sample)
            if mag > peak:
                peak = mag
    scale = (0.48 * 32767.0) / peak if peak > 0 else 0.0
    samples = array("h", (max(-32768, min(32767, round(v * scale))) for v in raw))
    if sys.byteorder != "little":
        samples.byteswap()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".wav", delete=False) as pending:
        pending_path = Path(pending.name)
    try:
        with wave.open(str(pending_path), "wb") as output:
            output.setparams((1, 2, samplerate, 0, "NONE", "not compressed"))
            output.writeframes(samples.tobytes())
        pcm16(pending_path)
        pending_path.replace(destination)
    finally:
        pending_path.unlink(missing_ok=True)
    return destination


def pcm16(path):
    with wave.open(str(path), "rb") as stream:
        if stream.getsampwidth() != 2 or stream.getnchannels() not in (1, 2) or stream.getcomptype() != "NONE":
            raise ValueError("Audio must be a 16-bit PCM WAV (mono or stereo): " + str(path))
        params = stream.getparams()
        frames = stream.readframes(params.nframes)
        if not params.nframes or len(frames) != params.nframes * params.nchannels * 2:
            raise ValueError("Empty or truncated WAV: " + str(path))
    return params, frames


def apply_volume(source, destination, volume):
    params, frames = pcm16(source)
    if volume == 100:
        out_bytes = frames
    elif volume == 0:
        out_bytes = bytes(len(frames))
    else:
        try:
            import numpy as np
            arr = np.frombuffer(frames, dtype="<i2").astype(np.float64)
            scaled = np.clip(np.rint(arr * volume / 100.0), -32768, 32767).astype("<i2")
            out_bytes = scaled.tobytes()
        except ImportError:
            samples = array("h")
            samples.frombytes(frames)
            if sys.byteorder != "little":
                samples.byteswap()
            for i, value in enumerate(samples):
                samples[i] = max(-32768, min(32767, round(value * volume / 100)))
            if sys.byteorder != "little":
                samples.byteswap()
            out_bytes = samples.tobytes()
    with wave.open(str(destination), "wb") as output:
        output.setparams(params)
        output.writeframes(out_bytes)
    return params.nframes / params.framerate


def _atomic_commit_wav(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".wav", delete=False) as pending:
        pending_path = Path(pending.name)
        pending.write(Path(source).read_bytes())
    try:
        pending_path.replace(target)
    finally:
        pending_path.unlink(missing_ok=True)


class AudioLibrary:
    def __init__(self, settings, voices=None, on_warning=None):
        self.settings = settings
        self._sapi_voices = list(voices) if voices is not None else None
        self._on_warning = on_warning
        self._voices_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight = {}
        self._warnings = set()

    @property
    def voices(self):
        return self._get_sapi_voices()

    def _warn_once(self, key, message):
        with self._voices_lock:
            if key in self._warnings:
                return
            self._warnings.add(key)
        if self._on_warning:
            self._on_warning(message)
        else:
            _safe_print(message)

    def _get_sapi_voices(self):
        with self._voices_lock:
            if self._sapi_voices is not None:
                return self._sapi_voices
            try:
                self._sapi_voices = installed_voices() if os.name == "nt" else []
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                self._sapi_voices = []
                self._warn_once(("sapi_detect",), f"系统音色检测失败，仍可使用预录 WAV：{error}")
            return self._sapi_voices

    def _path_lock(self, path):
        with self._inflight_lock:
            lock = self._inflight.get(path)
            if lock is None:
                lock = threading.Lock()
                self._inflight[path] = lock
            return lock

    def edge_voice_for(self, language, settings=None):
        settings = settings or self.settings
        configured = (settings.voices or {}).get(language, "").strip()
        return configured or DEFAULT_EDGE_VOICES[language]

    def edge_cache_path(self, utterance, voice=None, rate=None, settings=None):
        settings = settings or self.settings
        voice = voice or self.edge_voice_for(utterance.language, settings=settings)
        rate = rate if rate is not None else edge_rate_for(settings, utterance.language, utterance.rate_offset)
        digest = hashlib.sha256(json.dumps(
            ["edge", utterance.text, utterance.language, voice, rate],
            ensure_ascii=False,
        ).encode()).hexdigest()
        return settings.audio_dir / "cache" / utterance.language / (digest + ".wav")

    def sapi_cache_path(self, utterance, voice_name, rate, settings=None):
        settings = settings or self.settings
        digest = hashlib.sha256(json.dumps(
            [utterance.text, utterance.language, voice_name, rate],
            ensure_ascii=False,
        ).encode()).hexdigest()
        return settings.audio_dir / "cache" / utterance.language / (digest + ".wav")

    def _valid_cached(self, path):
        if path.is_file():
            try:
                pcm16(path)
                return True
            except (ValueError, wave.Error, EOFError, OSError):
                return False
        return False

    def is_cached(self, utterance):
        settings = self.settings
        recording = settings.audio_dir / utterance.audio_file
        if self._valid_cached(recording):
            return True
        if settings.tts_engine == "edge":
            return self._valid_cached(self.edge_cache_path(utterance, settings=settings))
        if self._sapi_voices is not None:
            voice = self._select_sapi_voice(utterance.language, use_primary_voices=True, settings=settings)
            if voice is not None:
                rate = sapi_rate_for(settings, utterance.language, utterance.rate_offset)
                return self._valid_cached(self.sapi_cache_path(utterance, voice["name"], rate, settings=settings))
        return False

    def _select_sapi_voice(self, language, use_primary_voices=True, settings=None):
        settings = settings or self.settings
        voices = self._get_sapi_voices()
        if use_primary_voices:
            preferred = ((settings.sapi_voices or {}).get(language, "").strip()
                         or (settings.voices or {}).get(language, "").strip() or None)
        else:
            preferred = (settings.sapi_voices or {}).get(language, "").strip() or None
        return next((v for v in voices if v["culture"].split("-")[0].lower() == language and
                     (not preferred or v["name"] == preferred)), None)

    def _resolve_edge(self, utterance, settings=None):
        settings = settings or self.settings
        voice = self.edge_voice_for(utterance.language, settings=settings)
        rate = edge_rate_for(settings, utterance.language, utterance.rate_offset)
        cached = self.edge_cache_path(utterance, voice, rate, settings=settings)
        if self._valid_cached(cached):
            return cached
        with self._path_lock(cached):
            if self._valid_cached(cached):
                return cached
            with tempfile.TemporaryDirectory(prefix="coach-edge-tts-") as directory:
                output = Path(directory) / "speech.wav"
                synthesize_edge(utterance.text, voice, rate, output)
                pcm16(output)
                _atomic_commit_wav(output, cached)
        return cached

    def _resolve_sapi(self, utterance, use_primary_voices=True, settings=None):
        settings = settings or self.settings
        voice = self._select_sapi_voice(utterance.language, use_primary_voices=use_primary_voices, settings=settings)
        if voice is None:
            raise ValueError(f"{utterance.language} 缺少对应音色或录音；请安装该语言音色，或导入 audio/{utterance.audio_file}")
        rate = sapi_rate_for(settings, utterance.language, utterance.rate_offset)
        cached = self.sapi_cache_path(utterance, voice["name"], rate, settings=settings)
        if self._valid_cached(cached):
            return cached
        with self._path_lock(cached):
            if self._valid_cached(cached):
                return cached
            with tempfile.TemporaryDirectory(prefix="coach-tts-") as directory:
                output = Path(directory) / "speech.wav"
                env = dict(os.environ, COACH_VOICE=voice["name"], COACH_RATE=str(rate),
                           COACH_WAV=str(output),
                           COACH_PHRASE=base64.b64encode(utterance.text.encode()).decode("ascii"))
                powershell(SYNTH_PS, env=env, timeout=max(30, len(utterance.text)))
                pcm16(output)
                _atomic_commit_wav(output, cached)
        return cached

    def resolve(self, utterance):
        settings = self.settings
        recording = settings.audio_dir / utterance.audio_file
        if recording.is_file():
            pcm16(recording)
            return recording
        if settings.tts_engine == "edge":
            try:
                return self._resolve_edge(utterance, settings=settings)
            except (OSError, RuntimeError, ValueError, wave.Error, EOFError, subprocess.SubprocessError) as edge_error:
                if settings.fallback_engine == "sapi":
                    self._warn_once(
                        ("edge_fallback", utterance.language),
                        f"Edge TTS 不可用（{utterance.language}），已尝试回退到本机 SAPI：{edge_error}",
                    )
                    try:
                        return self._resolve_sapi(utterance, use_primary_voices=False, settings=settings)
                    except (OSError, RuntimeError, ValueError, wave.Error, EOFError, subprocess.SubprocessError) as sapi_error:
                        raise RuntimeError(f"Edge TTS 失败（{edge_error}），且本机 SAPI 回退不可用：{sapi_error}") from sapi_error
                raise
        return self._resolve_sapi(utterance, use_primary_voices=True, settings=settings)

    def resolve_chime(self):
        settings = self.settings
        if not settings.chime.enabled or settings.chime.volume == 0:
            return None
        if settings.chime.file is not None:
            path = Path(settings.chime.file)
            if not path.is_file():
                raise ValueError(f"未找到自定义提示音文件：{path}")
            pcm16(path)
            return path
        cached = settings.audio_dir / "cache" / "chime" / "builtin-pa-v1.wav"
        if self._valid_cached(cached):
            return cached
        with self._path_lock(cached):
            if self._valid_cached(cached):
                return cached
            generate_chime_wav(cached)
        return cached

    def resolve_depart_beep(self):
        settings = self.settings
        cached = settings.audio_dir / "cache" / "chime" / DEPART_BEEP_CACHE_NAME
        if self._valid_cached(cached):
            return cached
        with self._path_lock(cached):
            if self._valid_cached(cached):
                return cached
            generate_depart_beep_wav(cached)
        return cached


class Speaker:
    def __init__(self, settings, synchronous=False):
        self.settings, self.synchronous = settings, synchronous
        voices = None
        if settings.tts_engine == "sapi" and settings.volume > 0:
            try:
                voices = installed_voices()
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                _safe_print("系统音色检测失败，仍可使用预录 WAV：", error)
                voices = []
        self.library = AudioLibrary(settings, voices)
        self.waiting = queue.Queue(1)
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.current = threading.Event()
        self.warnings = set()
        self._warnings_lock = threading.Lock()
        self._synth_pool = ThreadPoolExecutor(max_workers=MAX_SYNTH_WORKERS, thread_name_prefix="coach-synth")
        self.worker = None
        self._speaking = False
        self._now_playing = None
        self._prewarm_lock = threading.Lock()
        self._prewarm_cancel = threading.Event()
        self._prewarm_thread = None
        self._prewarm_state = {"running": False, "total": 0, "cached": 0, "ready": 0, "failed": 0}
        if not synchronous:
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()

    def _warn_once(self, key, prefix, error):
        with self._warnings_lock:
            if key in self.warnings:
                return
            self.warnings.add(key)
        _safe_print(prefix, error)

    def update_settings(self, settings):
        settings.validate()
        with self.lock:
            self.settings = settings
            self.library.settings = settings

    def status(self):
        with self.lock:
            speaking = self._speaking
            now_playing = dict(self._now_playing) if self._now_playing else None
        with self._prewarm_lock:
            prewarm = dict(self._prewarm_state)
        return {"speaking": speaking, "now_playing": now_playing, "prewarm": prewarm}

    def put(self, messages):
        if self.synchronous:
            self.play(messages, threading.Event())
            return
        with self.lock:
            self.current.set()
            if os.name == "nt":
                import winsound
                winsound.PlaySound(None, 0)
            self.current = threading.Event()
            try:
                self.waiting.get_nowait()
            except queue.Empty:
                pass
            self.waiting.put_nowait((messages, self.current))

    def prewarm(self, utterances, spacing=0.05, force=False, workers=None):
        """Pre-synthesize upcoming route utterances concurrently in the background."""
        settings = self.settings
        if (not force and not settings.prewarm) or (not force and settings.volume == 0) or not utterances or self.closed.is_set():
            return
        items = tuple(utterances)
        max_workers = DEFAULT_PREWARM_WORKERS if workers is None else max(1, int(workers))
        with self._prewarm_lock:
            self._prewarm_cancel.set()
            cancel = threading.Event()
            self._prewarm_cancel = cancel
            self._prewarm_state = {"running": True, "total": len(items), "cached": 0, "ready": 0, "failed": 0}
            thread = threading.Thread(
                target=self._run_prewarm,
                args=(items, cancel, spacing, max_workers),
                daemon=True,
            )
            self._prewarm_thread = thread
            thread.start()

    def _run_prewarm(self, utterances, cancel, spacing, max_workers=DEFAULT_PREWARM_WORKERS):
        settings = self.settings
        if settings.chime.enabled and settings.chime.volume > 0:
            try:
                self.library.resolve_chime()
            except (OSError, RuntimeError, ValueError, wave.Error, EOFError):
                pass
        try:
            self.library.resolve_depart_beep()
        except (OSError, RuntimeError, ValueError, wave.Error, EOFError):
            pass
        total = len(utterances)
        pending_items = [item for item in utterances if not self.library.is_cached(item)]
        pending = len(pending_items)
        cached_count = total - pending
        with self._prewarm_lock:
            if not cancel.is_set():
                self._prewarm_state = {
                    "running": pending > 0,
                    "total": total,
                    "cached": cached_count,
                    "ready": cached_count,
                    "failed": 0,
                }
        if pending == 0:
            _safe_print(f"线路语音已全部命中本地缓存（{total} 条），零延迟就绪。")
            return
        worker_count = max(1, min(max_workers, pending))
        _safe_print(
            f"后台预合成线路语音：共 {total} 条（已缓存 {cached_count} 条，待合成 {pending} 条，{worker_count} 路并发）..."
        )
        pending_iter = iter(pending_items)
        iter_lock = threading.Lock()
        progress_lock = threading.Lock()
        ready = cached_count
        failed = 0

        def prewarm_worker(worker_idx):
            nonlocal ready, failed
            if spacing > 0 and worker_idx > 0:
                if cancel.wait(min(spacing, 0.15) * worker_idx):
                    return
            while not self.closed.is_set() and not cancel.is_set():
                with iter_lock:
                    item = next(pending_iter, None)
                if item is None:
                    return
                ok = False
                try:
                    self.library.resolve(item)
                    ok = True
                except (OSError, RuntimeError, ValueError, wave.Error, EOFError, subprocess.SubprocessError) as error:
                    if not self.closed.is_set() and not cancel.is_set():
                        self._warn_once(
                            ("prewarm", item.language, type(error).__name__),
                            "预合成语音失败（仍将在播报时重试或保留文字）：",
                            error,
                        )
                with progress_lock:
                    if ok:
                        ready += 1
                    else:
                        failed += 1
                    cur_ready, cur_failed = ready, failed
                with self._prewarm_lock:
                    if not cancel.is_set():
                        self._prewarm_state = {
                            "running": True,
                            "total": total,
                            "cached": cached_count,
                            "ready": cur_ready,
                            "failed": cur_failed,
                        }
                if spacing > 0 and cancel.wait(spacing):
                    return

        workers = [
            threading.Thread(target=prewarm_worker, args=(idx,), daemon=True, name=f"coach-prewarm-{idx}")
            for idx in range(worker_count)
        ]
        for thread in workers:
            thread.start()
        for thread in workers:
            while thread.is_alive():
                if self.closed.is_set() or cancel.is_set():
                    return
                thread.join(timeout=0.1)

        with self._prewarm_lock:
            if not cancel.is_set():
                self._prewarm_state = {
                    "running": False,
                    "total": total,
                    "cached": cached_count,
                    "ready": ready,
                    "failed": failed,
                }
        if not self.closed.is_set() and not cancel.is_set():
            if failed:
                _safe_print(f"线路语音预合成结束：{ready}/{total} 条已就绪，{failed} 条失败。")
            else:
                _safe_print(f"线路语音预合成完成：{ready}/{total} 条已就绪。")

    def close(self):
        self.closed.set()
        with self._prewarm_lock:
            self._prewarm_cancel.set()
            self._prewarm_state["running"] = False
            prewarm_thread = self._prewarm_thread
        self.cancel()
        if self.worker:
            self.worker.join(timeout=1)
        if prewarm_thread and prewarm_thread.is_alive():
            prewarm_thread.join(timeout=1)
        self._synth_pool.shutdown(wait=False, cancel_futures=True)

    def cancel(self):
        with self.lock:
            self.current.set()
            self._speaking = False
            self._now_playing = None
            if os.name == "nt":
                import winsound
                winsound.PlaySound(None, 0)
            try:
                self.waiting.get_nowait()
            except queue.Empty:
                pass

    def _play_wav(self, source, volume, cancelled):
        import winsound
        with tempfile.TemporaryDirectory(prefix="coach-play-") as directory:
            output = Path(directory) / "play.wav"
            duration = apply_volume(source, output, volume)
            with self.lock:
                if cancelled.is_set() or self.closed.is_set():
                    return
                winsound.PlaySound(str(output), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            try:
                cancelled.wait(duration + 0.1)
            finally:
                with self.lock:
                    winsound.PlaySound(None, 0)

    def _resolve_task(self, message, cancelled):
        if self.closed.is_set() or cancelled.is_set():
            return None
        return self.library.resolve(message)

    def _wait_future(self, future, cancelled):
        while True:
            if self.closed.is_set() or cancelled.is_set():
                return None, True
            try:
                return future.result(timeout=0.03), False
            except FutureTimeoutError:
                continue

    def play(self, messages, cancelled):
        if not messages or self.settings.volume == 0 or self.closed.is_set() or cancelled.is_set():
            return
        messages = tuple(messages)
        chime_played = False
        played_any = False
        last_index = len(messages) - 1
        futures = []
        try:
            first = messages[0]
            with self.lock:
                self._speaking = True
                self._now_playing = {
                    "language": first.language,
                    "event": first.event,
                    "stop_id": first.stop_id,
                    "text": first.text,
                    "phase": "synthesizing",
                }
            for message in messages:
                if self.closed.is_set() or cancelled.is_set():
                    return
                try:
                    futures.append(self._synth_pool.submit(self._resolve_task, message, cancelled))
                except RuntimeError:
                    return
            for index, (message, future) in enumerate(zip(messages, futures)):
                settings = self.settings
                if self.closed.is_set() or cancelled.is_set() or settings.volume == 0:
                    return
                try:
                    if not future.done():
                        with self.lock:
                            self._speaking = True
                            self._now_playing = {
                                "language": message.language,
                                "event": message.event,
                                "stop_id": message.stop_id,
                                "text": message.text,
                                "phase": "synthesizing",
                            }
                    source, aborted = self._wait_future(future, cancelled)
                    if aborted or source is None or cancelled.is_set() or self.closed.is_set():
                        return
                    settings = self.settings
                    if settings.volume == 0:
                        return
                    if not chime_played and settings.chime.enabled and settings.chime.volume > 0:
                        chime_played = True
                        try:
                            chime_source = self.library.resolve_chime()
                            if chime_source is not None:
                                with self.lock:
                                    self._now_playing = {
                                        "language": message.language,
                                        "event": message.event,
                                        "stop_id": message.stop_id,
                                        "text": message.text,
                                        "phase": "chime",
                                    }
                                self._play_wav(chime_source, settings.chime.volume, cancelled)
                                if self.closed.is_set() or cancelled.is_set():
                                    return
                                if settings.chime.gap_ms and cancelled.wait(settings.chime.gap_ms / 1000):
                                    return
                        except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as chime_error:
                            self._warn_once(
                                ("chime", type(chime_error).__name__),
                                "广播提示音不可用（已跳过提示音）：",
                                chime_error,
                            )
                    with self.lock:
                        self._now_playing = {
                            "language": message.language,
                            "event": message.event,
                            "stop_id": message.stop_id,
                            "text": message.text,
                            "phase": "playing",
                        }
                    self._play_wav(source, self.settings.volume, cancelled)
                    played_any = True
                    if self.closed.is_set() or cancelled.is_set():
                        return
                    if index < last_index and self.settings.gap_ms:
                        if cancelled.wait(self.settings.gap_ms / 1000):
                            return
                except (OSError, RuntimeError, ValueError, wave.Error, EOFError, subprocess.SubprocessError) as error:
                    self._warn_once(
                        (message.language, type(error).__name__),
                        "语音不可用（已保留文字播报）：",
                        error,
                    )
            if (played_any and any(m.event == "depart" for m in messages)
                    and self.settings.volume > 0 and not self.closed.is_set() and not cancelled.is_set()):
                if DEPART_BEEP_GAP_MS and cancelled.wait(DEPART_BEEP_GAP_MS / 1000):
                    return
                try:
                    beep_source = self.library.resolve_depart_beep()
                    with self.lock:
                        self._now_playing = {
                            "language": "PA",
                            "event": "depart",
                            "stop_id": first.stop_id,
                            "text": f"起步提示音（{DEPART_BEEP_COUNT} 声）",
                            "phase": "alert",
                        }
                    self._play_wav(beep_source, self.settings.volume, cancelled)
                except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as beep_error:
                    self._warn_once(
                        ("depart_beep", type(beep_error).__name__),
                        "起步提示音不可用（已跳过）：",
                        beep_error,
                    )
        finally:
            for future in futures:
                future.cancel()
            with self.lock:
                self._speaking = False
                self._now_playing = None

    def run(self):
        while not self.closed.is_set():
            try:
                messages, cancelled = self.waiting.get(timeout=0.2)
            except queue.Empty:
                continue
            self.play(messages, cancelled)


def export_plan(path, messages):
    records = {message.audio_file: message.record() for message in messages}
    Path(path).write_text(json.dumps({"format": "PCM WAV, 16-bit, mono or stereo",
                                     "utterances": list(records.values())}, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
