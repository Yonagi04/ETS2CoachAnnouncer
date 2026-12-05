#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0600
#endif
#include <scssdk_telemetry.h>
#include <common/scssdk_telemetry_common_configs.h>
#include <common/scssdk_telemetry_common_channels.h>
#include <common/scssdk_telemetry_truck_common_channels.h>

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <limits>

constexpr auto nan_value = std::numeric_limits<double>::quiet_NaN();
constexpr unsigned max_stages = 128;
struct Stop {
    char id[96], name[256], type[32];
};
struct Leg {
    Stop source, destination;
    std::uint32_t flags, reserved;
};
struct Feed {
    std::uint32_t seq, magic;
    std::uint64_t session, tick;
    std::uint32_t trip, stage, count, flags;
    double speed, nav, scale, x, z;
    char stop_id[96], stop_name[256], stop_type[32], market[32];
    Leg route[max_stages];
};
static_assert(sizeof(Stop) == 384 && sizeof(Leg) == 776);
static_assert(sizeof(Feed) == 99824 && offsetof(Feed, route) == 496);
enum : unsigned { Active=1, Departed=2, Arrived=4, Paused=8, Completed=16 };
static Feed data{};
static void clear_motion() {
    data.speed = data.nav = data.scale = data.x = data.z = nan_value;
}
static void clear_job() {
    data.stage = data.count = 0; data.flags &= Paused;
    data.stop_id[0] = data.stop_name[0] = data.stop_type[0] = data.market[0] = 0;
    std::memset(data.route, 0, sizeof(data.route));
}
static void select_stop(Feed& feed) {
    const auto& stop = feed.route[feed.stage].destination;
    std::memcpy(feed.stop_id, stop.id, sizeof(stop.id));
    std::memcpy(feed.stop_name, stop.name, sizeof(stop.name));
    std::memcpy(feed.stop_type, stop.type, sizeof(stop.type));
}
// Completion can follow an empty configuration before the consumer polls.
static void deactivate_job() { data.flags &= Paused | Arrived | Completed; }
static void finish_job() {
    if (!data.count) return;
    data.stage = data.count - 1;
    data.route[data.stage].flags |= Arrived;
    data.flags = (data.flags & Paused) | Arrived | Completed;
    select_stop(data);
}
template<std::size_t N> static void copy_string(char (&dest)[N], const scs_value_t& v) {
    if (v.type != SCS_VALUE_TYPE_string || !v.value_string.value) return;
    std::size_t i=0;
    for (; i+1<N && v.value_string.value[i]; ++i) dest[i] = v.value_string.value[i];
    dest[i]=0;
}
static void load_job(const scs_named_value_t* attr) {
    if (!attr || !attr->name) { deactivate_job(); return; }
    // Keep the bounded route buffer off the game's callback stack.
    static Feed next;
    next = {};
    std::uint32_t current = SCS_U32_NIL, count = 0;
    std::size_t n = 0;
    for (; n < 8192 && attr[n].name; ++n) {
        const auto& a = attr[n];
        if (a.index != SCS_U32_NIL) continue;
        if (a.value.type == SCS_VALUE_TYPE_u32) {
            if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_bus_stages_current)) current = a.value.value_u32.value;
            if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_bus_stages_count)) count = a.value.value_u32.value;
        }
        if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_bus_job_market)) copy_string(next.market, a.value);
    }
    if (n == 8192 || !count || count > max_stages || current > count) { clear_job(); return; }
    for (std::size_t i = 0; i < n; ++i) {
        const auto& a = attr[i];
        if (a.index >= count) continue;
        auto& leg = next.route[a.index];
        if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_source_stop_id)) copy_string(leg.source.id, a.value);
        else if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_source_stop_name)) copy_string(leg.source.name, a.value);
        else if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_source_stop_type)) copy_string(leg.source.type, a.value);
        else if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_destination_stop_id)) copy_string(leg.destination.id, a.value);
        else if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_destination_stop_name)) copy_string(leg.destination.name, a.value);
        else if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_destination_stop_type)) copy_string(leg.destination.type, a.value);
        else if (a.value.type == SCS_VALUE_TYPE_u32 && a.value.value_u32.value != SCS_U32_NIL) {
            if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_source_stop_departure_time_actual)) leg.flags |= Departed;
            if (!std::strcmp(a.name, SCS_TELEMETRY_CONFIG_ATTRIBUTE_destination_stop_arrival_time_actual)) leg.flags |= Arrived;
        }
    }
    if (current == count && !(next.route[count-1].flags & Arrived)) { clear_job(); return; }
    bool same_route = count == data.count && !std::strcmp(next.market, data.market);
    for (unsigned i = 0; same_route && i < count; ++i) {
        same_route = !std::strcmp(next.route[i].source.id, data.route[i].source.id)
            && !std::strcmp(next.route[i].source.type, data.route[i].source.type)
            && !std::strcmp(next.route[i].destination.id, data.route[i].destination.id)
            && !std::strcmp(next.route[i].destination.type, data.route[i].destination.type);
    }
    if (!(data.flags & Active) || current < data.stage || !same_route) ++data.trip;
    data.stage = current < count ? current : count-1;
    data.count = count;
    data.flags = (data.flags & Paused) | Active | next.route[data.stage].flags;
    std::memcpy(data.market, next.market, sizeof(data.market));
    std::memcpy(data.route, next.route, sizeof(data.route));
    select_stop(data);
}

#if defined(_WIN32) && !defined(COACH_TEST)
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

static HANDLE mapping{};
static Feed* shared{};
#ifndef COACH_MAPPING_NAME
#define COACH_MAPPING_NAME L"Local\\ETS2CoachSidecarV2"
#endif
static std::uint64_t last_emit{};
static scs_telemetry_init_params_v101_t sdk{};
static bool registered[7]{}, channels[4]{};
static bool seen_frame{};
static constexpr scs_event_t events[] = {SCS_TELEMETRY_EVENT_configuration, SCS_TELEMETRY_EVENT_frame_end,
    SCS_TELEMETRY_EVENT_frame_start, SCS_TELEMETRY_EVENT_paused, SCS_TELEMETRY_EVENT_started, SCS_TELEMETRY_EVENT_gameplay};
static constexpr const char* names[] = {SCS_TELEMETRY_TRUCK_CHANNEL_speed, SCS_TELEMETRY_TRUCK_CHANNEL_navigation_distance,
    SCS_TELEMETRY_CHANNEL_local_scale, SCS_TELEMETRY_TRUCK_CHANNEL_world_placement};
static constexpr scs_value_type_t types[] = {SCS_VALUE_TYPE_float, SCS_VALUE_TYPE_float, SCS_VALUE_TYPE_float, SCS_VALUE_TYPE_dplacement};
static double* scalars[] = {&data.speed,&data.nav,&data.scale,nullptr};
static_assert(sizeof(events)/sizeof(*events) <= sizeof(registered)/sizeof(*registered));

static void publish(bool force=false) {
    if (!shared) return;
    const auto now=GetTickCount64();
    if (!force && now-last_emit < 150) return;
    data.tick = last_emit = now;
    auto seq = reinterpret_cast<volatile LONG*>(&shared->seq);
    InterlockedIncrement(seq);
    std::memcpy(reinterpret_cast<char*>(shared)+4,reinterpret_cast<const char*>(&data)+4,sizeof(Feed)-4);
    InterlockedIncrement(seq);
}
static SCSAPI_VOID on_channel(scs_string_t, scs_u32_t, const scs_value_t* value, scs_context_t ctx) {
    if (ctx) {
        *static_cast<double*>(ctx) = value && value->type==SCS_VALUE_TYPE_float ? value->value_float.value : nan_value;
    } else if (value && value->type==SCS_VALUE_TYPE_dplacement) {
        data.x = value->value_dplacement.position.x; data.z = value->value_dplacement.position.z;
    } else data.x = data.z = nan_value;
}
static SCSAPI_VOID on_event(scs_event_t event,const void* info,scs_context_t) {
    if (event == SCS_TELEMETRY_EVENT_frame_end) {
        publish(); return;
    }
    if (event == SCS_TELEMETRY_EVENT_frame_start) {
        const auto* f=static_cast<const scs_telemetry_frame_start_t*>(info);
        // A load/restart invalidates motion. Keep the last job until its configuration is resent.
        if (f && (f->flags & SCS_TELEMETRY_FRAME_START_FLAG_timer_restart)) {
            if (seen_frame) ++data.trip;
            clear_motion(); publish(true);
        }
        seen_frame=true; return;
    }
    if (event == SCS_TELEMETRY_EVENT_paused) data.flags |= Paused;
    else if (event == SCS_TELEMETRY_EVENT_started) data.flags &= ~Paused;
    else if (event == SCS_TELEMETRY_EVENT_configuration && info) {
        const auto& c=*static_cast<const scs_telemetry_configuration_t*>(info);
        if (!c.id) return;
        if (!std::strcmp(c.id,SCS_TELEMETRY_CONFIG_bus_job)) load_job(c.attributes);
        else if ((!std::strcmp(c.id,"job") || !std::strcmp(c.id,"car_job")) && c.attributes && c.attributes->name) clear_job();
        else return;
    } else if (event == SCS_TELEMETRY_EVENT_gameplay && info) {
        const auto& g=*static_cast<const scs_telemetry_gameplay_event_t*>(info);
        if (!g.id) return;
        if (!std::strcmp(g.id,"bus_job.cancelled")) clear_job();
        else if (!std::strcmp(g.id,"bus_job.completed") || !std::strcmp(g.id,"bus_job.delivered")) finish_job();
        else return;
    } else return;
    publish(true);
}
static void cleanup() {
    for (unsigned i=0;i<sizeof(events)/sizeof(*events);++i) if (registered[i]) { sdk.unregister_from_event(events[i]); registered[i]=false; }
    for (unsigned i=0;i<4;++i) if (channels[i]) { sdk.unregister_from_channel(names[i],SCS_U32_NIL,types[i]); channels[i]=false; }
    if (shared) { data.magic=0; publish(true); UnmapViewOfFile(shared); shared=nullptr; }
    if (mapping) { CloseHandle(mapping); mapping=nullptr; }
}
extern "C" SCSAPI_RESULT scs_telemetry_init(scs_u32_t version,const scs_telemetry_init_params_t* params) {
    if (version != SCS_TELEMETRY_VERSION_1_01) return SCS_RESULT_unsupported;
    if (!params) return SCS_RESULT_invalid_parameter;
    sdk = *static_cast<const scs_telemetry_init_params_v101_t*>(params);
    if (!sdk.common.game_id || std::strcmp(sdk.common.game_id,"eut2")) return SCS_RESULT_unsupported;
    if (!sdk.register_for_event || !sdk.unregister_from_event || !sdk.register_for_channel || !sdk.unregister_from_channel) return SCS_RESULT_generic_error;
    mapping=CreateFileMappingW(INVALID_HANDLE_VALUE,nullptr,PAGE_READWRITE,0,sizeof(Feed),COACH_MAPPING_NAME);
    if (!mapping) return SCS_RESULT_generic_error;
    if (GetLastError()==ERROR_ALREADY_EXISTS) { CloseHandle(mapping); mapping=nullptr; return SCS_RESULT_generic_error; }
    shared=static_cast<Feed*>(MapViewOfFile(mapping,FILE_MAP_WRITE,0,0,sizeof(Feed)));
    if (!shared) { cleanup(); return SCS_RESULT_generic_error; }
    data={}; seen_frame=false; data.magic=0x32534345u;
    data.session=(std::uint64_t(GetCurrentProcessId())<<32)^GetTickCount64(); data.flags=Paused; clear_motion(); publish(true);
    for (unsigned i=0;i<sizeof(events)/sizeof(*events);++i) {
        registered[i]=sdk.register_for_event(events[i],on_event,nullptr)==SCS_RESULT_ok;
        if (i < 5 && !registered[i]) { cleanup(); return SCS_RESULT_generic_error; }
    }
    for (unsigned i=0;i<4;++i) channels[i]=sdk.register_for_channel(names[i],SCS_U32_NIL,types[i],
        SCS_TELEMETRY_CHANNEL_FLAG_no_value | SCS_TELEMETRY_CHANNEL_FLAG_each_frame, on_channel,scalars[i])==SCS_RESULT_ok;
    if (!channels[0]) { cleanup(); return SCS_RESULT_generic_error; }
    if (sdk.common.log) sdk.common.log(SCS_LOG_TYPE_message,"[ETS2CoachSidecar] V2 route telemetry bridge ready");
    return SCS_RESULT_ok;
}
extern "C" SCSAPI_VOID scs_telemetry_shutdown() { cleanup(); }
#endif
