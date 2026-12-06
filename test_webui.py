from array import array
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import wave

from coach import ACTIVE, DEPARTED, Leg, Sample, Stations, Stop, demo
from speech import ChimeSettings, Scripts, Settings, Speaker
from webui import CoachRuntime, CoachWebServer, detect_lan_urls


def make_wav(path, values=(1000, -1000, 0, 20000, -20000)):
    samples = array("h", values)
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        out.writeframes(samples.tobytes())


def http_json(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=5) as res:
        return res.status, json.loads(res.read().decode("utf-8"))


def http_bytes(url, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=5) as res:
        return res.status, res.headers.get("Content-Type", ""), res.read()


class WebUITests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.config_path = self.root / "coach-settings.json"
        self.settings = Settings(
            tts_engine="edge",
            fallback_engine="none",
            volume=120,
            audio_dir=self.root / "audio",
            chime=ChimeSettings(enabled=True, volume=80, gap_ms=200),
            prewarm=False,
        )
        self.settings.save(self.config_path)
        self.scripts = Scripts(self.settings)
        self.stations = Stations()
        self.stations.points["line", "alpha"] = (0, 0)
        self.speaker = Mock(spec=Speaker)
        self.speaker.settings = self.settings
        from speech import AudioLibrary
        self.speaker.library = AudioLibrary(self.settings, [])
        self.speaker.status.return_value = {
            "speaking": False,
            "now_playing": None,
            "prewarm": {"running": False, "total": 0, "cached": 0, "ready": 0, "failed": 0},
        }

        def update_settings(new_settings):
            self.speaker.settings = new_settings
            self.speaker.library.settings = new_settings

        self.speaker.update_settings.side_effect = update_settings
        self.runtime = CoachRuntime(
            self.settings,
            self.scripts,
            speaker=self.speaker,
            stations=self.stations,
            config_path=self.config_path,
            mode="live",
        )
        self.server = CoachWebServer(self.runtime, host="127.0.0.1", port=0).start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.close()
        self.tempdir.cleanup()

    def test_static_files_and_path_traversal_protection(self):
        status, ctype, html = http_bytes(f"{self.base}/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        decoded_html = html.decode("utf-8")
        self.assertIn("ETS2 客车播报控制台", decoded_html)
        self.assertIn("btn-quick-depart", decoded_html)
        self.assertIn("btn-quick-refuel", decoded_html)
        self.assertIn("https://github.com/Yonagi04/ETS2CoachAnnouncer", decoded_html)
        self.assertIn("github-icon", decoded_html)
        status_js, ctype_js, js = http_bytes(f"{self.base}/app.js")
        self.assertEqual(status_js, 200)
        self.assertIn("javascript", ctype_js)
        self.assertGreater(len(js), 1000)
        with self.assertRaises(HTTPError) as ctx:
            http_bytes(f"{self.base}/../coach.py")
        self.assertEqual(ctx.exception.code, 404)

    def test_state_reports_demo_fallback_then_live_route_updates(self):
        status, state = http_json(f"{self.base}/api/state")
        self.assertEqual(status, 200)
        self.assertFalse(state["telemetry"]["connected"])
        self.assertFalse(state["route"]["is_live"])
        self.assertEqual(len(state["route"]["stops"]), 3)

        samples = list(demo())
        moving = samples[10]
        self.runtime.update_sample(moving)
        _, live = http_json(f"{self.base}/api/state")
        self.assertTrue(live["telemetry"]["connected"])
        self.assertTrue(live["telemetry"]["active"])
        self.assertEqual(live["telemetry"]["state"], "driving")
        self.assertTrue(live["route"]["is_live"])
        self.assertEqual([s["status"] for s in live["route"]["stops"]], ["origin", "active", "upcoming"])
        self.assertEqual(live["route"]["stops"][1]["localized"]["de"], "Köln")
        self.assertTrue(live["route"]["stops"][1]["has_coords"])

        final = samples[-1]
        self.runtime.update_sample(final)
        _, arrived = http_json(f"{self.base}/api/state")
        self.assertEqual(arrived["telemetry"]["state"], "arrived")
        self.assertEqual([s["status"] for s in arrived["route"]["stops"]], ["origin", "arrived", "arrived"])

    def test_tourist_viewpoint_route_reports_translations_and_coords(self):
        origin = Stop("hamburg", "汉堡", "city")
        vp = Stop("album.viewpoints.derostock", "罗斯托克市中心", "viewpoints")
        term = Stop("gdansk", "格但斯克", "city")
        route = (Leg(origin, vp), Leg(vp, term))
        sample = Sample(1, 2000, 1, 0, 2, ACTIVE | DEPARTED, 20, 15000, 10, 5956, -19015,
                        "album.viewpoints.derostock", "罗斯托克市中心", "viewpoints", "tourist_job", route)
        self.runtime.update_sample(sample)
        _, live = http_json(f"{self.base}/api/state")
        vp_stop = live["route"]["stops"][1]
        self.assertTrue(vp_stop["has_coords"])
        self.assertEqual(vp_stop["localized"]["en"], "Rostock City Center")
        self.assertEqual(vp_stop["localized"]["zh"], "罗斯托克市中心")
        self.assertEqual(vp_stop["localized"]["de"], "Rostock Stadtzentrum")
        self.assertEqual(vp_stop["localized"]["ja"], "ロストック市内中心部")

    def test_settings_live_patch_validation_and_persistence(self):
        status, updated = http_json(
            f"{self.base}/api/settings",
            method="POST",
            body={
                "volume": 145,
                "style": "concise",
                "languages": ["zh", "en"],
                "rates": {"zh": "-6%"},
                "voices": {"zh": "zh-CN-YunyangNeural"},
                "chime": {"enabled": False, "volume": 60},
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["settings"]["volume"], 145)
        self.assertEqual(updated["settings"]["style"], "concise")
        self.assertEqual(updated["settings"]["languages"], ["zh", "en"])
        self.assertEqual(updated["settings"]["effective_rates"]["zh"], "-6%")
        self.assertEqual(updated["settings"]["effective_voices"]["zh"], "zh-CN-YunyangNeural")
        self.assertFalse(updated["settings"]["chime"]["enabled"])
        self.assertEqual(self.speaker.settings.volume, 145)

        save_status, saved = http_json(f"{self.base}/api/settings/save", method="POST", body={})
        self.assertEqual(save_status, 200)
        self.assertTrue(saved["saved"])
        reloaded = Settings.load(self.config_path)
        self.assertEqual(reloaded.volume, 145)
        self.assertEqual(reloaded.style, "concise")
        self.assertEqual(reloaded.languages, ("zh", "en"))
        self.assertEqual(reloaded.rates["zh"], "-6%")
        self.assertFalse(reloaded.chime.enabled)

        with self.assertRaises(HTTPError) as ctx:
            http_json(f"{self.base}/api/settings", method="POST", body={"volume": 999})
        self.assertEqual(ctx.exception.code, 400)

    def test_preview_pc_announce_stop_and_history(self):
        status, preview = http_json(
            f"{self.base}/api/preview",
            method="POST",
            body={"event": "approach", "stop_id": "alpha", "stop_name": "科隆", "languages": ["de", "zh"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual([u["language"] for u in preview["utterances"]], ["de", "zh"])
        self.assertIn("Köln", preview["utterances"][0]["text"])
        self.assertIn("科隆", preview["utterances"][1]["text"])

        ann_status, ann = http_json(
            f"{self.base}/api/announce",
            method="POST",
            body={"language": "zh", "text": "各位旅客，前方服务区休息十分钟。"},
        )
        self.assertEqual(ann_status, 200)
        self.assertTrue(ann["queued"])
        self.assertEqual(self.speaker.put.call_count, 1)

        _, state = http_json(f"{self.base}/api/state")
        self.assertEqual(len(state["history"]), 1)
        self.assertEqual(state["history"][0]["source"], "manual_ui")
        self.assertEqual(state["history"][0]["utterances"][0]["text"], "各位旅客，前方服务区休息十分钟。")

        stop_status, stopped = http_json(f"{self.base}/api/stop", method="POST", body={})
        self.assertEqual(stop_status, 200)
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.speaker.cancel.call_count, 1)

    def test_audio_chime_and_synthesize_wav_streaming(self):
        status, ctype, chime_bytes = http_bytes(f"{self.base}/api/audio/chime")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "audio/wav")
        with wave.open(io.BytesIO(chime_bytes), "rb") as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(), stream.getframerate()), (1, 2, 24000))

        def fake_edge(text, voice, rate, destination):
            make_wav(destination)
            return destination

        with patch("speech.synthesize_edge", side_effect=fake_edge):
            st, ct, wav_bytes = http_bytes(
                f"{self.base}/api/audio/synthesize",
                method="POST",
                body={"language": "zh", "text": "前方即将到达科隆站。"},
            )
        self.assertEqual(st, 200)
        self.assertEqual(ct, "audio/wav")
        with wave.open(io.BytesIO(wav_bytes), "rb") as stream:
            self.assertEqual(stream.getsampwidth(), 2)
            self.assertGreater(stream.getnframes(), 0)

    def test_audio_synthesize_handles_parallel_requests_concurrently(self):
        barrier = threading.Barrier(4, timeout=2.0)

        def parallel_edge(text, voice, rate, destination):
            barrier.wait()
            make_wav(destination)
            return destination

        payloads = [
            ("en", "Next stop, Cologne."),
            ("zh", "下一站，科隆。"),
            ("de", "Nächster Halt: Köln."),
            ("ja", "次は、ケルンです。"),
        ]
        with patch("speech.synthesize_edge", side_effect=parallel_edge):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [
                    pool.submit(
                        http_bytes,
                        f"{self.base}/api/audio/synthesize",
                        "POST",
                        {"language": lang, "text": text},
                    )
                    for lang, text in payloads
                ]
                results = [f.result(timeout=5) for f in futures]
        self.assertEqual([r[0] for r in results], [200, 200, 200, 200])
        self.assertTrue(all(len(r[2]) > 44 for r in results))

    def test_voices_endpoint_and_lan_url_detection(self):
        fake = [{"name": "de-DE-TanjaNeural", "culture": "de-DE", "gender": "Female", "language": "de"}]
        with patch("webui.edge_voices", return_value=fake) as call:
            status, payload = http_json(f"{self.base}/api/voices?engine=edge")
            self.assertEqual(status, 200)
            self.assertEqual(payload["voices"], fake)
            # Second call hits in-memory cache.
            http_json(f"{self.base}/api/voices?engine=edge")
            self.assertEqual(call.call_count, 1)

        local_url, lan_urls = detect_lan_urls("0.0.0.0", 8765)
        self.assertEqual(local_url, "http://127.0.0.1:8765")
        self.assertTrue(all(u.endswith(":8765") for u in lan_urls))

    def test_depart_and_refuel_endpoints_and_post_beep_audio(self):
        st_dep, dep = http_json(f"{self.base}/api/preview", method="POST", body={"event": "depart"})
        self.assertEqual(st_dep, 200)
        self.assertEqual(dep["post_audio_url"], "/api/audio/depart-beep")
        self.assertGreater(dep["post_audio_gap_ms"], 0)
        self.assertEqual(len(dep["utterances"]), 4)
        self.assertTrue(all(u.get("rate_offset", 0) > 0 for u in dep["utterances"]))

        st_beep, ct_beep, beep_bytes = http_bytes(f"{self.base}/api/audio/depart-beep")
        self.assertEqual(st_beep, 200)
        self.assertEqual(ct_beep, "audio/wav")
        with wave.open(io.BytesIO(beep_bytes), "rb") as stream:
            self.assertEqual((stream.getnchannels(), stream.getsampwidth(), stream.getframerate()), (1, 2, 24000))
            self.assertAlmostEqual(stream.getnframes() / stream.getframerate(), 5.0, delta=0.05)

        captured_rates = []

        def fake_edge(text, voice, rate, destination):
            captured_rates.append(rate)
            make_wav(destination)
            return destination

        with patch("speech.synthesize_edge", side_effect=fake_edge):
            st_syn, ct_syn, _ = http_bytes(
                f"{self.base}/api/audio/synthesize",
                method="POST",
                body={"language": "zh", "text": "车辆即将启动，请坐稳扶好，不要靠近车门。", "rate_offset": 20},
            )
        self.assertEqual(st_syn, 200)
        self.assertEqual(ct_syn, "audio/wav")
        self.assertEqual(captured_rates, ["+15%"])

        st_ref, ref = http_json(f"{self.base}/api/preview", method="POST", body={"event": "refuel"})
        self.assertEqual(st_ref, 200)
        self.assertIsNone(ref["post_audio_url"])
        self.assertEqual(len(ref["utterances"]), 4)

        ann_dep_st, _ = http_json(f"{self.base}/api/announce", method="POST", body={"event": "depart"})
        ann_ref_st, _ = http_json(f"{self.base}/api/announce", method="POST", body={"event": "refuel"})
        self.assertEqual((ann_dep_st, ann_ref_st), (200, 200))
        _, state = http_json(f"{self.base}/api/state")
        self.assertEqual(state["history"][0]["event"], "refuel")
        self.assertEqual(state["history"][0]["stop_name"], "加油站安全提示")
        self.assertEqual(state["history"][1]["event"], "depart")
        self.assertEqual(state["history"][1]["stop_name"], "发车安全提示")

        # Enabling prewarm and changing style triggers prewarm for depart & refuel even without an active route.
        self.speaker.prewarm.reset_mock()
        http_json(f"{self.base}/api/settings", method="POST", body={"prewarm": True, "style": "warm"})
        self.assertEqual(self.speaker.prewarm.call_count, 1)
        prewarmed = self.speaker.prewarm.call_args.args[0]
        self.assertEqual({u.event for u in prewarmed}, {"depart", "refuel"})


if __name__ == "__main__":
    unittest.main()
