from array import array
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import wave

from coach import ACTIVE, DEPARTED, Announcer, Leg, Sample, Stations, Stop, demo
from speech import (AudioLibrary, ChimeSettings, DEPART_BEEP_CACHE_NAME,
                    DEPART_BEEP_COUNT, DEPART_BEEP_FREQ_HZ, EVENTS, LANGUAGES,
                    ROOT, Scripts, Settings, Speaker, Utterance, apply_volume,
                    clean_stop_text, edge_rate_for, export_plan,
                    generate_chime_wav, generate_depart_beep_wav, pcm16,
                    sapi_rate_for)

def wav(path, values=(1000,-1000,0,30000,-30000)):
    samples=array("h",values)
    if sys.byteorder!="little": samples.byteswap()
    with wave.open(str(path),"wb") as output:
        output.setparams((1,2,24000,0,"NONE","not compressed"))
        output.writeframes(samples.tobytes())

def samples(path):
    result=array("h")
    result.frombytes(pcm16(path)[1])
    if sys.byteorder!="little": result.byteswap()
    return list(result)

class SpeechTests(unittest.TestCase):
    def events(self):
        stations=Stations()
        stations.points["line","alpha"]=(0,0)
        brain=Announcer(stations)
        return [(event,s) for s in demo() for event in brain.step(s)]

    def test_all_drafts_cover_four_languages_and_six_scenarios(self):
        scripts=Scripts(Settings())
        self.assertEqual(set(scripts.styles),{"current","warm","concise","formal"})
        for style in scripts.styles.values():
            self.assertEqual(set(style),set(LANGUAGES))
            for phrases in style.values():
                self.assertEqual(set(phrases),set(EVENTS))
                for text in phrases.values():
                    self.assertNotIn("{",text.format(name="Cologne",terminal="Düsseldorf"))

    def test_station_names_cover_all_bundled_ets2_cities_in_four_languages(self):
        scripts=Scripts(Settings())
        map_path=ROOT/"station-map-ets2-1.62.tsv"
        rows=[line.split() for line in map_path.read_text(encoding="utf-8").splitlines()
              if line.strip() and not line.startswith("#")]
        map_cities={parts[1] for parts in rows if parts[0] in ("line","tourist")}
        map_viewpoints={parts[1] for parts in rows if parts[0]=="viewpoint"}
        self.assertEqual(len(map_cities),238)
        self.assertEqual(len(map_viewpoints),137)
        missing_cities=sorted(city for city in map_cities if city not in scripts.names)
        missing_viewpoints=sorted(vp for vp in map_viewpoints if vp not in scripts.names)
        self.assertEqual(missing_cities,[])
        self.assertEqual(missing_viewpoints,[])
        for stop_id,entry in scripts.names.items():
            self.assertEqual(set(entry),set(LANGUAGES),f"incomplete languages for {stop_id}")
            for lang,text in entry.items():
                self.assertTrue(isinstance(text,str) and text.strip(),f"empty {lang} name for {stop_id}")
                self.assertNotIn("<",text,f"markup leaked in {stop_id}.{lang}: {text}")
                if lang in ("en","de"):
                    self.assertFalse(any("\u4e00"<=ch<="\u9fff" for ch in text),
                                     f"untranslated CJK in {stop_id}.{lang}: {text}")

    def test_tourist_viewpoint_stop_translation_and_fallback(self):
        scripts=Scripts(Settings(style="formal"))
        for vp_id in ("derostock","album.viewpoints.derostock","unknown.viewpoint.id"):
            origin=Stop("hamburg","汉堡","city")
            vp=Stop(vp_id,"罗斯托克市中心","viewpoints")
            term=Stop("gdansk","格但斯克","city")
            route=(Leg(origin,vp),Leg(vp,term))
            sample=Sample(1,1000,1,0,2,ACTIVE|DEPARTED,20,12000,10,0,0,vp_id,"罗斯托克市中心","viewpoints","tourist_job",route)
            from coach import announcement
            messages=scripts.render(announcement(sample,"next"),sample)
            by_lang={m.language:m.text for m in messages}
            self.assertIn("Gdańsk",by_lang["en"])
            self.assertIn("Rostock City Center",by_lang["en"])
            self.assertNotIn("罗斯托克",by_lang["en"])
            self.assertIn("格但斯克",by_lang["zh"])
            self.assertIn("罗斯托克市中心",by_lang["zh"])
            self.assertIn("Danzig",by_lang["de"])
            self.assertIn("Rostock Stadtzentrum",by_lang["de"])
            self.assertNotIn("罗斯托克",by_lang["de"])
            self.assertIn("グダニスク",by_lang["ja"])
            self.assertIn("ロストック市内中心部",by_lang["ja"])
            self.assertNotIn("罗斯托克",by_lang["ja"])
            planned=scripts.render_route(sample,include_approach=True,start_stage=0)
            self.assertTrue(any(m.language=="en" and "Rostock City Center" in m.text for m in planned))
        # British spelling & <br> cleanup fallback
        self.assertEqual(scripts.station("unmapped","de","Rostock City Centre"),"Rostock Stadtzentrum")
        self.assertEqual(scripts.station("unmapped","zh","Greenhouses of<br>El Ejido"),"埃尔埃希多温室群")
        self.assertEqual(scripts.station("unmapped_mod","en","Scenic<br>Overlook"),"Scenic Overlook")
        self.assertEqual(clean_stop_text("  A<br/>B \n C "), "A B C")

    def test_order_and_localized_names_for_each_event(self):
        scripts=Scripts(Settings(style="warm"))
        events=self.events()
        first=scripts.render(*events[0])
        self.assertEqual([u.language for u in first],list(LANGUAGES))
        self.assertTrue(all(u.event=="welcome" for u in first))
        self.assertIn("Düsseldorf",first[0].text)
        self.assertIn("Cologne",first[0].text)
        self.assertIn("科隆",first[1].text)
        self.assertIn("Köln",first[2].text)
        self.assertIn("ケルン",first[3].text)
        arrived=scripts.render(*events[2])
        self.assertTrue(all(u.stop_id=="alpha" and u.event=="arrive" for u in arrived))
        for event,s in events:
            self.assertEqual([u.language for u in scripts.render(event,s)],list(LANGUAGES))

    def test_original_short_text_and_single_language_supported(self):
        event,s=self.events()[0]
        messages=Scripts(Settings(languages=("de",),style="current")).render(event,s)
        self.assertEqual(len(messages),1)
        self.assertEqual(messages[0].event,"next")
        self.assertIn("Köln",messages[0].text)

    def test_settings_validation_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory).resolve()
            config=Path(directory)/"settings.json"
            config.write_text(json.dumps({
                "volume":150,"audio_dir":"recordings","languages":["en","zh"],
                "tts_engine":"edge","fallback_engine":"sapi",
                "rates":{"en":"-5%","zh":-2},
                "chime":{"enabled":True,"volume":80,"gap_ms":200,"file":"ding.wav"},
                "prewarm":False
            }))
            settings=Settings.load(config)
            self.assertEqual((settings.volume,settings.languages,settings.audio_dir),(150,("en","zh"),base/"recordings"))
            self.assertEqual(edge_rate_for(settings,"en"),"-5%")
            self.assertEqual(edge_rate_for(settings,"zh"),"-10%")
            self.assertEqual(sapi_rate_for(settings,"en"),-1)
            self.assertEqual(sapi_rate_for(settings,"zh"),-2)
            self.assertEqual(settings.chime.file,base/"ding.wav")
            self.assertFalse(settings.prewarm)
            config.write_text(json.dumps({"chime":False,"fallback_engine":None}))
            minimal=Settings.load(config)
            self.assertFalse(minimal.chime.enabled)
            self.assertEqual(minimal.fallback_engine,"none")
            for invalid in ({"volume":201},{"volume":True},{"languages":["en","en"]},{"languages":["fr"]},
                            {"rate":11},{"rate":True},{"rate":"-60%"},{"rates":{"de":"-80%"}},
                            {"voices":{"de":123}},{"sapi_voices":{"fr":"X"}},
                            {"tts_engine":"azure"},{"fallback_engine":"edge"},
                            {"chime":123},{"chime":{"bad":1}},{"chime":{"volume":250}},
                            {"prewarm":"yes"},{"typo":1}):
                config.write_text(json.dumps(invalid))
                with self.assertRaises(ValueError): Settings.load(config)

    def test_gain_120_percent_clamps_and_mute_is_silent(self):
        with tempfile.TemporaryDirectory() as directory:
            source,target=Path(directory)/"source.wav",Path(directory)/"play.wav"
            wav(source)
            duration=apply_volume(source,target,120)
            self.assertEqual(samples(target),[1200,-1200,0,32767,-32768])
            self.assertAlmostEqual(duration,5/24000)
            apply_volume(source,target,0)
            self.assertEqual(samples(target),[0]*5)
            apply_volume(source,target,100)
            self.assertEqual(samples(source),samples(target))

    def test_recordings_work_without_installed_voice_and_take_priority(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(audio_dir=Path(directory))
            utterance=Utterance("de","Wir haben Köln erreicht.","arrive","koln")
            recording=Path(directory)/utterance.audio_file
            recording.parent.mkdir(parents=True)
            wav(recording)
            with patch("speech.synthesize_edge") as edge_synth, patch("speech.powershell") as sapi_synth:
                self.assertEqual(AudioLibrary(settings,[]).resolve(utterance),recording)
                edge_synth.assert_not_called()
                sapi_synth.assert_not_called()

    def test_missing_language_does_not_use_other_language_voice(self):
        library=AudioLibrary(Settings(tts_engine="sapi"),[{"name":"English","culture":"en-US"}])
        with self.assertRaisesRegex(ValueError,"de"):
            library.resolve(Utterance("de","Deutsch","next","koln"))

    def test_tts_cache_keys_include_voice_rate_and_text_but_not_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="sapi",audio_dir=Path(directory))
            voices=[{"name":"English","culture":"en-US"},{"name":"Other","culture":"en-GB"}]
            utterance=Utterance("en","Next stop, Cologne.","next","koln")
            def synth(script,**kwargs): wav(kwargs["env"]["COACH_WAV"])
            with patch("speech.powershell",side_effect=synth) as call:
                first=AudioLibrary(settings,voices).resolve(utterance)
                self.assertEqual(AudioLibrary(replace(settings,volume=170),voices).resolve(utterance),first)
                self.assertEqual(call.call_count,1)
                changed=AudioLibrary(replace(settings,rate=1),voices).resolve(utterance)
                self.assertNotEqual(first,changed)
                voice=AudioLibrary(replace(settings,voices={"en":"Other"}),voices).resolve(utterance)
                self.assertNotEqual(first,voice)
                text=AudioLibrary(settings,voices).resolve(replace(utterance,text="New wording"))
                self.assertNotEqual(first,text)

    def test_edge_tts_caches_by_voice_per_language_rate_and_text_not_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",audio_dir=Path(directory),
                              voices={"de":"de-DE-TanjaNeural"},rates={"de":"-4%"})
            utterance=Utterance("de","Wir haben Köln erreicht.","arrive","koln")
            def fake_edge(text,voice,rate,destination):
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=fake_edge) as call:
                first=AudioLibrary(settings,[]).resolve(utterance)
                self.assertEqual(AudioLibrary(replace(settings,volume=180),[]).resolve(utterance),first)
                self.assertEqual(call.call_count,1)
                self.assertEqual(call.call_args.args[:3],(utterance.text,"de-DE-TanjaNeural","-4%"))
                changed_rate=AudioLibrary(replace(settings,rates={"de":"-8%"}),[]).resolve(utterance)
                self.assertNotEqual(first,changed_rate)
                changed_voice=AudioLibrary(replace(settings,voices={"de":"de-DE-ChristophNeural"}),[]).resolve(utterance)
                self.assertNotEqual(first,changed_voice)
                changed_text=AudioLibrary(settings,[]).resolve(replace(utterance,text="Neuer Text"))
                self.assertNotEqual(first,changed_text)

    def test_edge_tts_falls_back_to_sapi_ignoring_edge_voice_names(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",fallback_engine="sapi",audio_dir=Path(directory),
                              voices={"en":"en-GB-SoniaNeural"})
            sapi_list=[{"name":"Microsoft Zira Desktop","culture":"en-US"}]
            utterance=Utterance("en","Next stop, Cologne.","next","koln")
            warnings=[]
            def fake_sapi(script,**kwargs): wav(kwargs["env"]["COACH_WAV"])
            with patch("speech.synthesize_edge",side_effect=RuntimeError("offline")), \
                 patch("speech.powershell",side_effect=fake_sapi) as sapi_call:
                resolved=AudioLibrary(settings,sapi_list,on_warning=warnings.append).resolve(utterance)
                self.assertTrue(resolved.is_file())
                self.assertEqual(sapi_call.call_count,1)
                self.assertEqual(sapi_call.call_args.kwargs["env"]["COACH_VOICE"],"Microsoft Zira Desktop")
                self.assertEqual(len(warnings),1)
            no_fallback=replace(settings,fallback_engine="none")
            with patch("speech.synthesize_edge",side_effect=RuntimeError("offline")), \
                 patch("speech.powershell") as sapi_call:
                with self.assertRaisesRegex(RuntimeError,"offline"):
                    AudioLibrary(no_fallback,sapi_list).resolve(utterance)
                sapi_call.assert_not_called()

    def test_builtin_chime_is_valid_pcm16_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            chime_path=generate_chime_wav(Path(directory)/"chime.wav")
            params,_=pcm16(chime_path)
            self.assertEqual((params.nchannels,params.sampwidth,params.framerate),(1,2,24000))
            self.assertGreater(params.nframes/params.framerate,1.0)

    def test_depart_beep_wav_has_seven_distinct_pulses(self):
        with tempfile.TemporaryDirectory() as directory:
            beep_path=generate_depart_beep_wav(Path(directory)/"depart-beep.wav")
            params,_=pcm16(beep_path)
            self.assertEqual((params.nchannels,params.sampwidth,params.framerate),(1,2,24000))
            self.assertAlmostEqual(params.nframes/params.framerate,5.0,delta=0.05)
            pcm=samples(beep_path)
            # Measure 10ms windows and count transitions from silence to active beep tone.
            step=params.framerate//100
            active=[max(abs(v) for v in pcm[i:i+step])>1000 for i in range(0,len(pcm),step)]
            pulses=sum(1 for i,flag in enumerate(active) if flag and (i==0 or not active[i-1]))
            self.assertEqual(pulses,DEPART_BEEP_COUNT)
            # Verify tone fundamental frequency is lowered (~640 Hz via zero crossings in first pulse steady state).
            window=pcm[int(0.05*params.framerate):int(0.25*params.framerate)]
            crossings=sum(1 for a,b in zip(window,window[1:]) if a<=0<b)
            est_freq=crossings/0.20
            self.assertAlmostEqual(est_freq,DEPART_BEEP_FREQ_HZ,delta=30)

    def test_special_events_prewarm_caches_depart_refuel_and_alert_wavs(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",fallback_engine="none",audio_dir=Path(directory),
                              chime=ChimeSettings(enabled=True,volume=75),prewarm=True)
            scripts=Scripts(settings)
            special=scripts.render_special_events()
            self.assertEqual(len(special),len(LANGUAGES)*2)
            self.assertEqual({u.event for u in special},{"depart","refuel"})
            def fake_edge(text,voice,rate,destination):
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=fake_edge):
                speaker=Speaker(settings,synchronous=True)
                speaker.prewarm(special,spacing=0)
                if speaker._prewarm_thread:
                    speaker._prewarm_thread.join(timeout=5)
                self.assertTrue(all(speaker.library.is_cached(u) for u in special))
                self.assertTrue((Path(directory)/"cache"/"chime"/"builtin-pa-v1.wav").is_file())
                self.assertTrue((Path(directory)/"cache"/"chime"/DEPART_BEEP_CACHE_NAME).is_file())
                speaker.close()

    def test_depart_uses_faster_rate_and_plays_seven_beeps_after_speech(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",fallback_engine="none",audio_dir=Path(directory),
                              rates={"en":"-4%","zh":"-4%","de":"-4%","ja":"-4%"},gap_ms=0,
                              chime=ChimeSettings(enabled=False))
            scripts=Scripts(settings)
            messages=scripts.render_preview(event="depart")
            self.assertEqual([m.language for m in messages],list(LANGUAGES))
            by_lang={m.language:m for m in messages}
            self.assertEqual(by_lang["zh"].text,"车辆即将启动，请坐稳扶好，不要靠近车门。")
            self.assertTrue(all(m.rate_offset>0 for m in messages))
            self.assertEqual(edge_rate_for(settings,"zh",by_lang["zh"].rate_offset),"+16%")
            self.assertEqual(sapi_rate_for(settings,"zh",by_lang["zh"].rate_offset),3)
            captured_rates=[]
            def fake_edge(text,voice,rate,destination):
                captured_rates.append(rate)
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=fake_edge):
                fast_path=AudioLibrary(settings,[]).resolve(by_lang["zh"])
                normal_path=AudioLibrary(settings,[]).resolve(replace(by_lang["zh"],rate_offset=0))
            self.assertEqual(captured_rates,["+16%","-4%"])
            self.assertNotEqual(fast_path,normal_path)
            if sys.platform=="win32":
                played=[]
                sources={}
                for lang in LANGUAGES:
                    p=Path(directory)/f"{lang}.wav"
                    wav(p)
                    sources[lang]=p
                with patch("winsound.PlaySound"):
                    speaker=Speaker(settings,synchronous=True)
                    speaker.library.resolve=lambda msg: sources[msg.language]
                    speaker._play_wav=lambda src,vol,cancel: played.append(Path(src).stem)
                    cancelled=Mock(spec=threading.Event)
                    cancelled.is_set.return_value=False
                    cancelled.wait.return_value=False
                    speaker.play(messages,cancelled)
                    self.assertEqual(played,[*LANGUAGES,Path(DEPART_BEEP_CACHE_NAME).stem])
                    played.clear()
                    speaker.library.resolve=Mock(side_effect=RuntimeError("no audio"))
                    speaker.play(messages,cancelled)
                    self.assertEqual(played,[])
                    speaker.close()

    def test_refuel_scripts_rendered_in_all_languages_without_rate_boost(self):
        scripts=Scripts(Settings(style="formal"))
        messages=scripts.render_preview(event="refuel")
        self.assertEqual([m.language for m in messages],list(LANGUAGES))
        self.assertTrue(all(m.rate_offset==0 and m.text.strip() for m in messages))
        self.assertIn("加油",next(m.text for m in messages if m.language=="zh"))

    def test_changed_text_cannot_reuse_old_recording(self):
        original=Utterance("en","Next stop, Cologne.","next","koln")
        self.assertNotEqual(original.audio_file,replace(original,text="Our next stop is Cologne.").audio_file)
        self.assertNotEqual(original.audio_file,replace(original,language="de").audio_file)

    def test_invalid_audio_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"bad.wav"
            with wave.open(str(path),"wb") as stream:
                stream.setparams((1,1,24000,0,"NONE","not compressed"))
                stream.writeframes(b"\x80\x80")
            with self.assertRaises(ValueError): pcm16(path)

    @unittest.skipUnless(sys.platform=="win32","Windows playback adapter")
    def test_playback_is_in_language_order_and_cancelled_work_is_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            sources={}
            for lang in LANGUAGES:
                path=Path(directory)/f"{lang}.wav"
                wav(path)
                sources[lang]=path
            messages=Scripts(Settings()).render(*self.events()[0])
            with patch("speech.installed_voices",return_value=[]),patch("winsound.PlaySound") as sound:
                speaker=Speaker(Settings(gap_ms=0,chime=ChimeSettings(enabled=False)),synchronous=True)
                resolved=[]
                played=[]
                resolve_lock=threading.Lock()
                def resolve(message):
                    with resolve_lock:
                        resolved.append(message.language)
                    return sources[message.language]
                orig_play_wav=speaker._play_wav
                def track_play(source,volume,cancelled):
                    played.append(Path(source).stem)
                    return orig_play_wav(source,volume,cancelled)
                speaker.library.resolve=resolve
                speaker._play_wav=track_play
                cancelled=Mock(spec=threading.Event)
                cancelled.is_set.return_value=False
                cancelled.wait.return_value=False
                speaker.play(messages,cancelled)
                self.assertEqual(played,list(LANGUAGES))
                self.assertEqual(set(resolved),set(LANGUAGES))
                resolved_before_cancel=len(resolved)
                cancelled.is_set.return_value=True
                speaker.play(messages,cancelled)
                self.assertEqual(len(resolved),resolved_before_cancel)
                self.assertEqual(sum(1 for call in sound.call_args_list if call.args[0]),4)
                speaker.close()

    @unittest.skipUnless(sys.platform=="win32","Windows playback adapter")
    def test_playback_synthesizes_languages_in_parallel_and_preserves_order_with_chime(self):
        with tempfile.TemporaryDirectory() as directory:
            sources={}
            for lang in LANGUAGES:
                path=Path(directory)/f"{lang}.wav"
                wav(path)
                sources[lang]=path
            settings=Settings(audio_dir=Path(directory),gap_ms=0,
                              chime=ChimeSettings(enabled=True,volume=75,gap_ms=0))
            messages=Scripts(settings).render(*self.events()[0])
            barrier=threading.Barrier(len(LANGUAGES),timeout=2.0)
            played=[]
            events_log=[]
            with patch("winsound.PlaySound"):
                speaker=Speaker(settings,synchronous=True)
                def parallel_resolve(message):
                    # All 4 languages must enter resolve concurrently or Barrier raises.
                    barrier.wait()
                    if message.language=="en":
                        time.sleep(0.06)
                    events_log.append(("resolved",message.language))
                    return sources[message.language]
                def track_play(source,volume,cancelled):
                    stem=Path(source).stem
                    label="chime" if stem=="builtin-pa-v1" else stem
                    played.append(label)
                    events_log.append(("played",label))
                speaker.library.resolve=parallel_resolve
                speaker._play_wav=track_play
                speaker.play(messages,threading.Event())
                # Chime plays once after first utterance resolves, followed by strict language order.
                self.assertEqual(played,["chime",*LANGUAGES])
                self.assertLess(events_log.index(("resolved","en")),events_log.index(("played","chime")))
                speaker.close()

    @unittest.skipUnless(sys.platform=="win32","Windows playback adapter")
    def test_cancel_unblocks_slow_synthesis_and_allows_immediate_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            fast_wav=Path(directory)/"fast.wav"
            wav(fast_wav)
            settings=Settings(audio_dir=Path(directory),gap_ms=0,chime=ChimeSettings(enabled=False))
            slow_msg=(Utterance("en","Slow utterance","next","alpha"),)
            fast_msg=(Utterance("zh","Fast utterance","next","beta"),)
            started=threading.Event()
            release_slow=threading.Event()
            played_fast=threading.Event()
            with patch("winsound.PlaySound"):
                speaker=Speaker(settings,synchronous=False)
                def resolve(message):
                    if message.stop_id=="alpha":
                        started.set()
                        release_slow.wait(timeout=5.0)
                        return fast_wav
                    return fast_wav
                def track_play(source,volume,cancelled):
                    played_fast.set()
                speaker.library.resolve=resolve
                speaker._play_wav=track_play
                try:
                    speaker.put(slow_msg)
                    self.assertTrue(started.wait(timeout=2.0))
                    t0=time.perf_counter()
                    speaker.put(fast_msg)
                    self.assertTrue(played_fast.wait(timeout=1.5))
                    self.assertLess(time.perf_counter()-t0,1.0)
                finally:
                    release_slow.set()
                    speaker.close()

    def test_prewarm_runs_concurrently_tracks_partial_cache_and_cancels_promptly(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",fallback_engine="none",audio_dir=Path(directory),
                              chime=ChimeSettings(enabled=False),prewarm=True)
            utterances=tuple(Utterance(lang,f"Announcement {i} {lang}","next",f"stop_{i}")
                             for i in range(2) for lang in LANGUAGES)
            # Pre-cache the first utterance so prewarm starts from cached=1 and skips it.
            pre_cached=utterances[0]
            def fake_edge_init(text,voice,rate,destination):
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=fake_edge_init):
                speaker=Speaker(settings,synchronous=True)
                speaker.library.resolve(pre_cached)
            barrier=threading.Barrier(4,timeout=2.0)
            barrier_count=0
            barrier_lock=threading.Lock()
            def concurrent_edge(text,voice,rate,destination):
                nonlocal barrier_count
                with barrier_lock:
                    should_wait=barrier_count<4
                    if should_wait:
                        barrier_count+=1
                if should_wait:
                    barrier.wait()
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=concurrent_edge) as call:
                speaker.prewarm(utterances,spacing=0,workers=4)
                speaker._prewarm_thread.join(timeout=5)
                self.assertEqual(call.call_count,len(utterances)-1)
                state=speaker.status()["prewarm"]
                self.assertFalse(state["running"])
                self.assertEqual(state["total"],len(utterances))
                self.assertEqual(state["cached"],1)
                self.assertEqual(state["ready"],len(utterances))
                self.assertEqual(state["failed"],0)
            # Cancellation while prewarm workers are blocked should exit promptly.
            block=threading.Event()
            entered=threading.Event()
            active_lock=threading.Lock()
            active_workers=0
            all_done=threading.Event()
            all_done.set()
            extra=tuple(Utterance(lang,f"Blocked {lang}","next","gamma") for lang in LANGUAGES)
            def blocking_edge(text,voice,rate,destination):
                nonlocal active_workers
                with active_lock:
                    active_workers+=1
                    all_done.clear()
                try:
                    entered.set()
                    block.wait(timeout=5.0)
                    raise RuntimeError("cancelled during test")
                finally:
                    with active_lock:
                        active_workers-=1
                        if active_workers==0:
                            all_done.set()
            with patch("speech.synthesize_edge",side_effect=blocking_edge):
                speaker.prewarm(extra,spacing=0,workers=4)
                self.assertTrue(entered.wait(timeout=2.0))
                t0=time.perf_counter()
                speaker.close()
                self.assertLess(time.perf_counter()-t0,1.0)
                block.set()
                self.assertTrue(all_done.wait(timeout=2.0))

    @unittest.skipUnless(sys.platform=="win32","Windows playback adapter")
    def test_chime_plays_once_before_multilingual_sequence_and_skips_when_all_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/"source.wav"
            wav(source)
            settings=Settings(audio_dir=Path(directory),gap_ms=0,
                              chime=ChimeSettings(enabled=True,volume=75,gap_ms=0))
            messages=Scripts(settings).render(*self.events()[0])
            with patch("winsound.PlaySound") as sound:
                speaker=Speaker(settings,synchronous=True)
                speaker.library.resolve=lambda message: source
                cancelled=Mock(spec=threading.Event)
                cancelled.is_set.return_value=False
                cancelled.wait.return_value=False
                speaker.play(messages,cancelled)
                # 1 chime + 4 language utterances = 5 PlaySound start calls.
                self.assertEqual(sum(1 for call in sound.call_args_list if call.args[0]),5)
                sound.reset_mock()
                speaker.library.resolve=Mock(side_effect=RuntimeError("no audio"))
                speaker.play(messages,cancelled)
                self.assertEqual(sum(1 for call in sound.call_args_list if call.args[0]),0)
                speaker.close()

    def test_route_render_and_prewarm_populate_all_event_caches(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(tts_engine="edge",fallback_engine="none",audio_dir=Path(directory),prewarm=True)
            scripts=Scripts(settings)
            events=self.events()
            first_sample=next(demo())
            planned=scripts.render_route(first_sample,include_approach=True,start_stage=0)
            live_keys={(u.language,u.text) for event,s in events for u in scripts.render(event,s)}
            planned_keys={(u.language,u.text) for u in planned}
            self.assertEqual(planned_keys,live_keys)
            def fake_edge(text,voice,rate,destination):
                wav(destination)
                return destination
            with patch("speech.synthesize_edge",side_effect=fake_edge) as call:
                speaker=Speaker(settings,synchronous=True)
                speaker.prewarm(planned,spacing=0)
                if speaker._prewarm_thread:
                    speaker._prewarm_thread.join(timeout=5)
                self.assertEqual(call.call_count,len(planned))
                self.assertTrue(all(speaker.library.is_cached(u) for u in planned))
                speaker.close()

    def test_preview_cli_supports_negative_percent_rate_and_custom_text(self):
        result=subprocess.run(
            [sys.executable,str(ROOT/"coach.py"),"--preview","approach","--lang","de","--rate","-6%","--no-voice"],
            check=True,capture_output=True,text=True,encoding="utf-8",
        )
        self.assertIn("[de]",result.stdout)
        self.assertIn("Köln",result.stdout)
        self.assertIn("(-6%)",result.stdout)
        custom=subprocess.run(
            [sys.executable,str(ROOT/"coach.py"),"--preview","--lang","zh","--text","测试客车广播","--no-voice"],
            check=True,capture_output=True,text=True,encoding="utf-8",
        )
        self.assertIn("[zh] 测试客车广播",custom.stdout)

    def test_plan_export_and_cli_log_are_consistent(self):
        with tempfile.TemporaryDirectory() as directory:
            plan=Path(directory)/"plan.json"
            log=Path(directory)/"ride.jsonl"
            subprocess.run([sys.executable,str(ROOT/"coach.py"),"--demo","--no-voice","--style","warm","--log",str(log)],
                           check=True,stdout=subprocess.DEVNULL)
            subprocess.run([sys.executable,str(ROOT/"tools/export_audio_plan.py"),str(log),"--output",str(plan)],
                           check=True,stdout=subprocess.DEVNULL)
            records=json.loads(plan.read_text(encoding="utf-8"))["utterances"]
            self.assertEqual(len(records),24)
            self.assertEqual([u["language"] for u in records[:4]],list(LANGUAGES))
            self.assertEqual(records[0]["event"],"welcome")
            second=Path(directory)/"demo-plan.json"
            subprocess.run([sys.executable,str(ROOT/"coach.py"),"--style","warm","--export-audio-plan",str(second)],
                           check=True,stdout=subprocess.DEVNULL)
            self.assertEqual(json.loads(second.read_text(encoding="utf-8"))["utterances"],records)

if __name__=="__main__": unittest.main()
