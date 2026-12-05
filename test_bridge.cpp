#if !defined(_WIN32)
#define COACH_TEST
#endif
#define COACH_MAPPING_NAME L"Local\\ETS2CoachSidecarTestV2"
#include "bridge.cpp"
#include <cassert>
#include <iostream>
#include <string>
static scs_named_value_t u32(const char* name, unsigned index, unsigned v) {
    scs_named_value_t a{}; a.name=name; a.index=index; a.value.type=SCS_VALUE_TYPE_u32; a.value.value_u32.value=v; return a;
}
static scs_named_value_t str(const char* name, unsigned index, const char* v) {
    scs_named_value_t a{}; a.name=name; a.index=index; a.value.type=SCS_VALUE_TYPE_string; a.value.value_string.value=v; return a;
}
#if defined(_WIN32)
// Python reads the real Windows mapping using the production Reader.
static int serve() {
    scs_telemetry_init_params_v101_t params{};
    params.common.game_id="eut2";
    params.register_for_event=[](scs_event_t,scs_telemetry_event_callback_t,scs_context_t) { return SCS_RESULT_ok; };
    params.unregister_from_event=[](scs_event_t) { return SCS_RESULT_ok; };
    params.register_for_channel=[](scs_string_t,scs_u32_t,scs_value_type_t,scs_u32_t,scs_telemetry_channel_callback_t,scs_context_t) { return SCS_RESULT_ok; };
    params.unregister_from_channel=[](scs_string_t,scs_u32_t,scs_value_type_t) { return SCS_RESULT_ok; };
    if (scs_telemetry_init(SCS_TELEMETRY_VERSION_1_01,&params)!=SCS_RESULT_ok) {
        std::cerr << "Cannot open isolated test mapping\n"; return 1;
    }
    on_event(SCS_TELEMETRY_EVENT_started,nullptr,nullptr);
    scs_named_value_t attrs[]={
        u32("bus.stages.count",SCS_U32_NIL,2),u32("bus.stages.current",SCS_U32_NIL,0),
        str("bus_job.market",SCS_U32_NIL,"company_job"),
        str("source_stop.id",0,"origin"),str("source_stop.name",0,u8"始发站"),
        str("source_stop.type",0,"city"),
        str("destination_stop.id",0,"alpha"),str("destination_stop.name",0,u8"科隆"),
        str("destination_stop.type",0,"city"),
        str("source_stop.id",1,"alpha"),str("source_stop.name",1,u8"科隆"),
        str("source_stop.type",1,"city"),
        str("destination_stop.id",1,"beta"),str("destination_stop.name",1,u8"杜塞尔多夫"),
        str("destination_stop.type",1,"city"),
        u32("source_stop.departure_time.actual",0,0),
        u32("destination_stop.arrival_time.actual",0,SCS_U32_NIL),{}
    };
    scs_telemetry_configuration_t config{}; config.id="bus_job"; config.attributes=attrs;
    on_event(SCS_TELEMETRY_EVENT_configuration,&config,nullptr);
    std::cout << "ready\n" << std::flush;
    std::string command;
    while (std::getline(std::cin,command)) {
        if (command=="advance") {
            attrs[1].value.value_u32.value=1;
            attrs[16].value.value_u32.value=120;
            on_event(SCS_TELEMETRY_EVENT_configuration,&config,nullptr);
        } else if (command=="empty") {
            config.attributes=nullptr;
            on_event(SCS_TELEMETRY_EVENT_configuration,&config,nullptr);
        } else if (command=="finish") {
            scs_telemetry_gameplay_event_t event{}; event.id="bus_job.completed";
            on_event(SCS_TELEMETRY_EVENT_gameplay,&event,nullptr);
        } else if (command=="quit") break;
        else return 2;
        std::cout << "ok\n" << std::flush;
    }
    scs_telemetry_shutdown();
    return 0;
}
#endif

int main(int argc,char** argv) {
#if defined(_WIN32)
    if (argc==2 && !std::strcmp(argv[1],"--serve")) return serve();
#endif
    clear_motion(); assert(data.speed!=data.speed);
    scs_named_value_t attrs[]={
        u32("bus.stages.count",SCS_U32_NIL,2), u32("bus.stages.current",SCS_U32_NIL,0),
        str("destination_stop.id",0,"first"),str("destination_stop.id",1,"second"),
        str("destination_stop.name",0,"First"),str("destination_stop.name",1,"Second"),
        str("bus_job.market",SCS_U32_NIL,"company_job"),
        u32("source_stop.departure_time.actual",0,0),
        u32("destination_stop.arrival_time.actual",0,SCS_U32_NIL),
        u32("source_stop.departure_time.actual",1,42),
        str("source_stop.id",0,"origin"),str("source_stop.name",0,"Origin"),
        str("source_stop.id",1,"first"),
        str("source_stop.type",0,"city"),str("destination_stop.type",0,"city"),
        str("destination_stop.type",1,"city"),
        u32("destination_stop.arrival_time.actual",1,SCS_U32_NIL),{}
    };
    load_job(attrs);
    assert(data.trip==1 && data.stage==0 && data.count==2 && data.flags==(Active|Departed));
    assert(std::strcmp(data.stop_id,"first")==0 && std::strcmp(data.stop_name,"First")==0);
    assert(std::strcmp(data.route[0].source.id,"origin")==0);
    assert(std::strcmp(data.route[1].destination.id,"second")==0);
    assert(data.route[0].flags==Departed && data.route[1].flags==Departed);
    load_job(attrs); assert(data.trip==1);
    attrs[1].value.value_u32.value=1; attrs[8].value.value_u32.value=123; load_job(attrs);
    assert(data.trip==1 && data.stage==1 && data.flags==(Active|Departed));
    assert(data.route[0].flags==(Departed|Arrived));
    assert(std::strcmp(data.stop_id,"second")==0 && std::strcmp(data.stop_name,"Second")==0);
    attrs[1].value.value_u32.value=0; load_job(attrs);
    assert(data.trip==2);
    assert(data.flags & Arrived);
    attrs[16].value.value_u32.value=0;
    attrs[1].value.value_u32.value=2; load_job(attrs);
    assert(data.stage==1 && data.flags==(Active|Departed|Arrived));
    load_job(nullptr); assert(!(data.flags & Active) && data.count==2);
    finish_job(); assert(data.flags==(Arrived|Completed) && !std::strcmp(data.stop_id,"second"));
    load_job(nullptr); assert(data.flags==(Arrived|Completed));
    clear_job(); finish_job(); assert(data.flags==0 && data.count==0 && !data.stop_id[0]);
    attrs[1].value.value_u32.value=0; load_job(attrs);
    auto trip=data.trip;
    attrs[3]=str("destination_stop.id",1,"other"); load_job(attrs); assert(data.trip==trip+1);
    attrs[0].value.value_u32.value=max_stages+1; load_job(attrs); assert(!data.count && !(data.flags & Active));
    attrs[0].value.value_u32.value=2; attrs[1].value.value_u32.value=2;
    attrs[16].value.value_u32.value=SCS_U32_NIL; load_job(attrs); assert(!(data.flags & Active));
    std::cout << "PASS: full route, indexed arrival history, trip identity, completion ordering and bounds\n";
}
