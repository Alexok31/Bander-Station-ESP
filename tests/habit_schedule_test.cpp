#include "../BendeRadio/HabitSchedule.h"
constexpr bool habits() {
    BenderHabits::Schedule s;
    if (s.step(0,0,300000,true,1,45,0) != -1) return false;
    if (s.step(297999,0,300000,true,1,45,0) != -1) return false;
    if (s.step(298000,0,300000,true,1,45,0) != 0) return false;
    if (s.step(298500,0,300000,true,1,45,0) != -1) return false;
    if (s.step(1000000,0,300000,true,1,45,0) != -1) return false; // already asleep
    BenderHabits::Schedule busy;
    busy.step(0,0,0,true,2,80,0);
    if (busy.step(180000,0,0,false,2,80,0) != -1) return false;
    if (busy.step(180001,0,0,true,2,80,0) != -1) return false; // no backlog
    if (busy.step(360001,0,0,true,2,80,0) != 0) return false;
    // Every character can use the user's recordings, never synthetic slots 2/3.
    BenderHabits::Schedule recorded;
    recorded.step(0,0,0,true,2,45,0);
    if (recorded.step(180000,0,0,true,2,45,0) != 0) return false;
    if (recorded.step(360000,0,0,true,2,45,0) != 1) return false;
    if (recorded.step(540002,0,0,true,2,45,2) != 4) return false;
    for (uint32_t random = 0; random < 100; ++random) {
        BenderHabits::Schedule pool;
        int previous = -1;
        for (unsigned n = 0; n < 4; ++n) {
            const int clip = pool.choose(random);
            if ((clip != 0 && clip != 1 && clip != 4) || clip == previous) return false;
            previous = clip;
        }
    }
    BenderHabits::Schedule off;
    if (off.step(298000,0,300000,true,0,100,0) != -1) return false;
    BenderHabits::Schedule rollover;
    rollover.step(UINT32_MAX-100000,UINT32_MAX-100000,0,true,2,100,0);
    if (rollover.step(80000,UINT32_MAX-100000,0,true,2,100,0) != 0) return false;
    return true;
}
static_assert(habits(), "Habits must respect quiet mode, music/dialogue, sleep and rollover");
