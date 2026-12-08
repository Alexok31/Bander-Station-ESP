#include "../BendeRadio/IdleEyes.h"
#include <cassert>
#include <cstdio>

int main() {
    IdleEyes::Life eyes;
    auto f=eyes.step(0,false,true,true,300000,300000,3);
    assert(f.visible && f.leftLid==4 && f.rightLid==4);
    f=eyes.step(100,true,true,true,0,300000,3);
    assert(f.leftLid==4 && f.rightLid==4);
    f=eyes.step(700,true,true,true,600,300000,3);
    assert(f.visible && f.leftLid==0 && f.rightLid>0);
    // Listening/AI immediately supersedes the awakening, with no delayed replay.
    assert(!eyes.step(800,true,false,false,0,300000,3).visible);
    assert(!eyes.step(900,true,true,true,0,300000,3).visible);

    IdleEyes::Life sleepy;
    sleepy.step(0,true,true,true,0,300000,1);
    f=sleepy.step(280000,true,true,true,280000,300000,1);
    assert(f.visible && f.leftLid>=1);
    f=sleepy.step(299900,true,true,true,299900,300000,1);
    assert(f.visible && f.leftLid>=3);
    assert(sleepy.step(300000,false,true,true,300000,300000,1).leftLid==4);
    // 'Never sleep' does not accidentally become drowsy after long inactivity.
    assert(!sleepy.step(400000,true,false,false,400000,0,1).visible);
    assert(!sleepy.step(401000,true,true,true,401000,0,1).visible);

    IdleEyes::Life idle;
    bool scene=false;
    for(uint32_t t=0;t<240000;t+=150) {
        f=idle.step(t,true,true,true,t,0,2);
        assert(f.x>=1 && f.x<=5 && f.y>=1 && f.y<=5);
        assert(f.leftLid<=7 && f.rightLid<=7);
        if(f.visible && f.x!=3) {
            assert(t>=60000); scene=true;
            assert(!idle.step(t+1,true,false,false,0,0,2).visible);
            assert(!idle.step(t+2,true,true,true,0,0,2).visible);
            break;
        }
    }
    assert(scene);
    IdleEyes::Life wrap;
    wrap.step(UINT32_MAX-600u,false,true,true,300000,300000,1);
    wrap.step(UINT32_MAX-500u,true,true,true,0,300000,1);
    f=wrap.step(99,true,true,true,600,300000,1);
    assert(f.visible && f.leftLid==0 && f.rightLid>0);
    // No scenes during music, no animation when disabled. Include clock wrap.
    for(uint32_t t=0;t<180000;t+=150) {
        assert(!idle.step(UINT32_MAX-10000u+t,true,true,false,t,0,2).visible);
        assert(!idle.step(UINT32_MAX-10000u+t,true,true,true,t,0,0).visible);
    }
    puts("IdleEyes: sleep/wake, immediate preemption, scenes, disabled/music and wrap passed");
}
