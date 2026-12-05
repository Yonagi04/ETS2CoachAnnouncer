import math
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from coach import (ACTIVE, ARRIVED, COMPLETED, DEFAULT_THRESHOLD, DEPARTED, PAUSED, MAGIC, WIRE, HEADER,
                   LEG_WIRE, MAX_STAGES, Announcer, Reader, Stations, Stop, Leg, demo, unpack, route_text)

class CoachTests(unittest.TestCase):
    def setup_run(self):
        st=Stations()
        st.points.clear()
        st.points["line","alpha"]=(0,0)
        return Announcer(st), list(demo())
    def events(self):
        brain, samples=self.setup_run()
        return [e for s in samples for e in brain.step(s)]
    def test_full_trip(self):
        events=self.events()
        self.assertEqual([e[:2] for e in events],[
            ("next","科隆"),("approach","科隆"),
            ("arrive","科隆"),("next","杜塞尔多夫"),
            ("approach_terminal","杜塞尔多夫"),("arrive_terminal","杜塞尔多夫")])
        self.assertEqual([events[i][3] for i in (1,4)],["station_radius","terminal_gps"])
        self.assertEqual((events[2].stop_id,events[2].stage),("alpha",0))
    def test_no_mid_stop_coords_skips_approach_not_departure(self):
        brain,samples=self.setup_run()
        brain.stations.points.clear()
        self.assertEqual([e[0] for s in samples for e in brain.step(s)],
                         ["next","arrive","next","approach_terminal","arrive_terminal"])
    def test_join_mid_leg_no_fake_departure(self):
        brain,samples=self.setup_run()
        self.assertEqual([e[0] for s in samples[30:110] for e in brain.step(s)],["approach"])
    def test_paused_or_arrived_no_announcement(self):
        for flag in (PAUSED,ARRIVED):
            brain,samples=self.setup_run()
            self.assertEqual([e for s in samples for e in brain.step(replace(s,flags=s.flags|flag))],[])
    def test_duplicate_snapshot_not_recounted(self):
        brain,samples=self.setup_run()
        self.assertEqual(self.events(),[e for s in samples for _ in range(3) for e in brain.step(s)])
    def test_middle_does_not_use_navigation_by_default(self):
        brain,samples=self.setup_run()
        brain.stations.points.clear()
        frames=[replace(s,nav=max(100,1500-i*10)) for i,s in enumerate(samples) if s.stage==0]
        self.assertEqual([e[0] for s in frames for e in brain.step(s)],["next"])
    def test_rollback_motion_and_teleport(self):
        brain,samples=self.setup_run()
        s=samples[0]
        frames=[s,replace(s,tick=2000,speed=20,flags=ACTIVE|DEPARTED),
               replace(s,tick=2200,speed=20,flags=ACTIVE|DEPARTED,x=100)]
        frames += [replace(frames[-1],tick=2200+i*200,x=100-i) for i in range(1,9)]
        self.assertEqual([e for f in frames for e in brain.step(f)],[])
    def test_wire_layout_and_stale_marker(self):
        self.assertEqual((HEADER.size,LEG_WIRE.size,WIRE.size),(496,776,99824))
        leg=LEG_WIRE.pack(b"essen","埃森".encode(),b"city",b"koeln","科隆".encode(),b"city",DEPARTED,0)
        raw=WIRE.pack(2,MAGIC,42,100,1,0,1,ACTIVE,1,2,3,4,5,b"koeln","科隆".encode(),b"city",b"company_job",
                      leg+bytes(LEG_WIRE.size*(MAX_STAGES-1)))
        s=unpack(raw)
        self.assertEqual((s.session,s.stop,s.name,s.z),(42,"koeln","科隆",5))
        self.assertEqual(s.route,(Leg(Stop("essen","埃森","city"),Stop("koeln","科隆","city"),DEPARTED),))
        self.assertEqual(s.sequence,2)
        self.assertIsNone(unpack(b'\x03'+raw[1:]))
        self.assertIsNone(unpack(raw[:-1]))
        self.assertIsNone(unpack(bytes(WIRE.size)))
        self.assertIsNone(unpack(raw[:HEADER.size]))
        old=bytearray(raw)
        old[4:8]=(0x31534345).to_bytes(4,"little")
        self.assertIsNone(unpack(old))
        bad=bytearray(raw)
        bad[32:36]=(MAX_STAGES+1).to_bytes(4,"little")
        self.assertIsNone(unpack(bad))
    def test_map_lookup_namespaces_and_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"coords.tsv"
            p.write_text("# test\nline alpha 20 10\ntourist alpha 30 40\nline beta 10 20\nline beta 10 30\n",encoding="utf-8")
            st=Stations(p)
            s=next(demo())
            self.assertEqual(st.lookup(s),(20,10))
            self.assertEqual(st.lookup(replace(s,market="tourist_job")),(30,40))
            self.assertIsNone(st.lookup(replace(s,stop="beta")))
    def test_arrival_without_speed_position_or_map(self):
        brain,samples=self.setup_run()
        brain.stations.points.clear()
        first=replace(samples[5],speed=math.nan,x=math.nan,z=math.nan)
        self.assertEqual(brain.step(first),[])
        arrival=replace(first,tick=first.tick+200,flags=ACTIVE|DEPARTED|ARRIVED)
        self.assertEqual([e[:2] for e in brain.step(arrival)],[("arrive","科隆")])
        self.assertEqual(brain.step(replace(arrival,tick=arrival.tick+200)),[])
    def test_arrival_during_pause_waits_for_resume(self):
        brain,samples=self.setup_run()
        brain.step(samples[10])
        arrival=replace(samples[10],tick=4000,flags=ACTIVE|DEPARTED|ARRIVED|PAUSED)
        self.assertEqual(brain.step(arrival),[])
        self.assertEqual([e.event for e in brain.step(replace(arrival,tick=4200,flags=arrival.flags&~PAUSED))],["arrive"])
    def test_already_arrived_at_start_does_not_replay(self):
        brain,samples=self.setup_run()
        self.assertEqual(brain.step(samples[-1]),[])
        self.assertEqual(brain.step(replace(samples[-1],tick=52000)),[])
    def test_default_threshold_is_5000_and_survives_city_scale_drop(self):
        brain,samples=self.setup_run()
        self.assertEqual(DEFAULT_THRESHOLD,5000)
        self.assertEqual(brain.threshold,5000)
        base=replace(samples[1],scale=19,x=400,speed=25)
        # Highway at scale=19: 400*19 = 7600m (> 5000m), then enters city scale=3: ~1170m (<= 5000m).
        frames=[replace(base,tick=1000+i*200,x=400-i*4) for i in range(4)]
        frames+=[replace(base,tick=1800+i*200,scale=3,x=384-i*4) for i in range(10)]
        events=[e for f in frames for e in brain.step(f)]
        self.assertEqual([e.event for e in events],["approach"])
        self.assertLessEqual(events[0].distance,5000)
    def test_origin_departure_armed_while_paused_triggers_welcome_without_midleg_replay(self):
        brain,samples=self.setup_run()
        # Accept job & finish boarding while paused; first unpaused frame already has DEPARTED.
        paused_pre=replace(samples[0],tick=1000,flags=ACTIVE|PAUSED)
        paused_departed=replace(samples[0],tick=1200,flags=ACTIVE|DEPARTED|PAUSED)
        self.assertEqual(brain.step(paused_pre),[])
        self.assertEqual(brain.step(paused_departed),[])
        driving=[replace(samples[i],tick=2000+i*200,flags=ACTIVE|DEPARTED) for i in range(1,15)]
        events=[e for f in driving for e in brain.step(f)]
        self.assertEqual([(e.event,e.stage,e.stop_id) for e in events],[("next",0,"alpha")])
        # A later mid-leg reload (trip bump) must not replay origin departure.
        reloaded=[replace(samples[i],tick=10000+i*200,trip=2,flags=ACTIVE|DEPARTED) for i in range(1,15)]
        self.assertEqual([e for f in reloaded for e in brain.step(f)],[])
    def test_origin_departure_survives_paused_trip_restart_before_first_move(self):
        brain,samples=self.setup_run()
        paused_pre=replace(samples[0],tick=1000,trip=1,flags=ACTIVE|PAUSED)
        self.assertEqual(brain.step(paused_pre),[])
        # Teleport/load into origin bay bumps trip while still pre-departure/boarding, then unpauses departed.
        driving=[replace(samples[i],tick=2000+i*200,trip=2,flags=ACTIVE|DEPARTED) for i in range(1,15)]
        events=[e for f in driving for e in brain.step(f)]
        self.assertEqual([(e.event,e.stage,e.stop_id) for e in events],[("next",0,"alpha")])
    def test_terminal_completion_survives_empty_poll(self):
        brain,samples=self.setup_run()
        moving=next(s for s in samples if s.stage==1 and s.flags&DEPARTED)
        brain.step(moving)
        empty=replace(moving,tick=moving.tick+200,flags=0)
        self.assertEqual(brain.step(empty),[])
        completed=replace(empty,tick=empty.tick+200,flags=COMPLETED|ARRIVED,
                          route=(empty.route[0],replace(empty.route[1],flags=DEPARTED|ARRIVED)))
        events=brain.step(completed)
        self.assertEqual([e[:2] for e in events],[("arrive_terminal","杜塞尔多夫")])
        self.assertEqual(events[0].source,"sdk_completion")
        self.assertEqual(brain.step(replace(completed,tick=completed.tick+200)),[])
    def test_cancellation_and_new_trip_do_not_invent_arrival(self):
        for reset in (dict(flags=0,count=0,route=(),stop=""),dict(trip=2,flags=ACTIVE|ARRIVED),dict(session=2,flags=ACTIVE|ARRIVED)):
            brain,samples=self.setup_run()
            brain.step(samples[10])
            self.assertEqual(brain.step(replace(samples[10],tick=5000,**reset)),[])
    def test_stage_advance_without_confirmation_does_not_invent_arrival(self):
        brain,samples=self.setup_run()
        brain.step(samples[10])
        next_leg=next(s for s in samples if s.stage==1)
        next_leg=replace(next_leg,route=tuple(replace(leg,flags=0) for leg in next_leg.route))
        self.assertEqual(brain.step(next_leg),[])
    def test_changed_previous_target_does_not_confirm_arrival(self):
        brain,samples=self.setup_run()
        brain.step(samples[10])
        next_leg=next(s for s in samples if s.stage==1)
        other=replace(next_leg.route[0],destination=Stop("other","Other","city"))
        self.assertEqual(brain.step(replace(next_leg,route=(other,next_leg.route[1]))),[])
    def test_distinct_sequences_at_same_tick_are_processed(self):
        brain,samples=self.setup_run()
        brain.step(replace(samples[10],sequence=2))
        self.assertEqual([e.event for e in brain.step(replace(samples[10],sequence=4,flags=ACTIVE|ARRIVED))],["arrive"])
    def test_short_leg_still_announces_departure(self):
        brain,samples=self.setup_run()
        frames=[replace(s,x=200-i) for i,s in enumerate(samples[:20])]
        self.assertEqual([e.event for s in frames for e in brain.step(s)],["next"])
    def test_disable_approach_preserves_departure_and_arrival(self):
        brain,samples=self.setup_run()
        brain.threshold=0
        self.assertEqual([e.event for s in samples for e in brain.step(s)],
                         ["next","arrive","next","arrive_terminal"])
    def test_multiple_intermediate_arrivals_keep_original_stage(self):
        brain,samples=self.setup_run()
        gamma=Stop("gamma","终点","city")
        route=samples[0].route+(Leg(samples[0].route[-1].destination,gamma),)
        first=replace(samples[10],count=3,route=route)
        self.assertEqual(brain.step(first),[])
        route=(replace(route[0],flags=ARRIVED),route[1],route[2])
        second=replace(first,tick=10000,stage=1,stop="beta",name="杜塞尔多夫",flags=ACTIVE,route=route)
        route=(route[0],replace(route[1],flags=ARRIVED),route[2])
        third=replace(second,tick=20000,stage=2,stop="gamma",name="终点",route=route)
        final=replace(third,tick=30000,flags=ACTIVE|ARRIVED)
        events=[e for s in (second,third,final) for e in brain.step(s)]
        self.assertEqual([(e.event,e.stop_id,e.stage) for e in events],
                         [("arrive","alpha",0),("arrive","beta",1),("arrive_terminal","gamma",2)])
    def test_bundled_map_and_stop_aliases(self):
        st=Stations(Path(__file__).resolve().parent/"station-map-ets2-1.62.tsv")
        self.assertEqual(len(st.points),416)
        s=next(demo())
        self.assertIsNotNone(st.lookup(replace(s,stop="koln")))
        self.assertEqual(st.lookup(replace(s,stop="koln",market="tourist_job")),st.lookup(replace(s,stop="koln")))
        self.assertIsNotNone(st.lookup(replace(s,type="viewpoints",stop="album.viewpoints.atbrenner")))
        self.assertEqual(st.lookup(replace(s,type="viewpoints",stop="derostock")),
                         st.lookup(replace(s,type="viewpoint",stop="album.viewpoints.derostock")))
    def test_full_route_and_demo_log_previous_stop(self):
        self.assertEqual(route_text(next(demo())),"始发站 → 科隆 → 杜塞尔多夫")
        with tempfile.TemporaryDirectory() as d:
            log=Path(d)/"events.jsonl"
            subprocess.run([sys.executable,str(Path(__file__).resolve().parent/"coach.py"),"--demo","--no-voice","--log",str(log)],
                           check=True,stdout=subprocess.DEVNULL)
            import json
            rows=[json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["event"],"route")
            self.assertEqual([leg["destination"]["id"] for leg in rows[0]["stages"]],["alpha","beta"])
            events=[row for row in rows if row["event"]!="route"]
            self.assertEqual(len(events),6)
            self.assertEqual((events[2]["event"],events[2]["stop_id"],events[2]["stage"]),("arrive","alpha",0))
    @unittest.skipUnless(os.name=="nt" and os.getenv("COACH_BRIDGE_TEST"),"set COACH_BRIDGE_TEST to the native test executable")
    def test_windows_shared_memory_route_and_arrivals(self):
        process=subprocess.Popen([os.environ["COACH_BRIDGE_TEST"],"--serve"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE,text=True)
        reader=Reader(r"Local\ETS2CoachSidecarTestV2")
        try:
            self.assertEqual(process.stdout.readline().strip(),"ready")
            first=reader.read()
            self.assertIsNotNone(first)
            self.assertEqual(route_text(first),"始发站 → 科隆 → 杜塞尔多夫")
            brain=Announcer(Stations())
            self.assertEqual(brain.step(first),[])
            def command(value):
                process.stdin.write(value+"\n")
                process.stdin.flush()
                self.assertEqual(process.stdout.readline().strip(),"ok")
                sample=reader.read()
                self.assertIsNotNone(sample)
                return sample
            advanced=command("advance")
            self.assertEqual(advanced.stage,1)
            events=brain.step(advanced)
            self.assertEqual([e[:2] for e in events],[("arrive","科隆")])
            self.assertEqual((events[0].stop_id,events[0].stage),("alpha",0))
            self.assertEqual(brain.step(command("empty")),[])
            self.assertEqual([e[:2] for e in brain.step(command("finish"))],[("arrive_terminal","杜塞尔多夫")])
        finally:
            reader.close()
            if process.poll() is None:
                try:
                    process.stdin.write("quit\n")
                    process.stdin.flush()
                except (BrokenPipeError,OSError):
                    pass
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        self.assertEqual(process.returncode,0)
if __name__=="__main__":
    unittest.main()
