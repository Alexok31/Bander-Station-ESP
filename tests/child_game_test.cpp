#include "../BendeRadio/ChildGame.h"
constexpr bool childSequences() {
    for (uint8_t game=1;game<=3;++game) {
        ChildGame::Sequence s; s.start(game,0);
        uint32_t now=0;
        for (uint8_t i=0;i<ChildGame::count(game);++i) {
            const auto expected=ChildGame::step(game,i);
            if (s.next(now,false)!=expected.clip || s.face()!=expected.face) return false;
            if (s.next(now+1000,true)!=-1) return false; // no overlap
            now+=2000;
            if (s.next(now,false)!=-1) return false; // start pause after drain
            if (s.next(now+expected.pauseMs-1,false)!=-1) return false;
            now+=expected.pauseMs;
            // next() advances and emits atomically; inspect that on the next loop.
        }
        if (s.next(now,false)!=-1 || s.game) return false;
        if (s.next(now+10000,false)!=-1) return false; // never restart itself
    }
    ChildGame::Sequence s;
    s.start(255,0); if(s.game || s.next(0,false)!=-1) return false;
    s.start(1,UINT32_MAX-1000);
    if(s.next(UINT32_MAX-1000,false)!=0) return false;
    if(s.next(999,true)!=-1 || !s.game) return false; // wrap isn't timeout
    if(s.next(89000,true)!=-1 || s.game) return false; // stuck playback times out
    return true;
}
static_assert(childSequences(), "Child games must pause, end, avoid overlap and time out across rollover");
