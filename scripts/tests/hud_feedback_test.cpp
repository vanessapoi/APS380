/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef WIN32
#define WIN32
#endif
#include "../../external/torcs-1.3.10/src/modules/graphic/ssggraph/aps380_hud.h"
#include <initializer_list>
#include <iostream>

static int checks=0;
static void require(bool value,const char *name) {
    if (!value) {std::cerr<<"FAILED: "<<name<<'\n';exit(1);} ++checks;
}
static std::string message(int status=1,int alarm=0) {
    std::ostringstream s;s<<"APS380HUD2 123 456 1 123-trial-0";
    for(int i=0;i<aps380_hud::COUNT;++i)s<<' '<<(i==1?status:i==2?alarm:0);
    return s.str();
}
int main() {
    aps380_hud::Frame frame;
    require(aps380_hud::parse(message().c_str(),123,frame),"normal packet");
    require(aps380_hud::parse(message(1,2).c_str(),123,frame)&&frame.value[2]==2,"red discharge alert");
    require(aps380_hud::parse(message(1,3).c_str(),123,frame)&&frame.value[2]==3,"red charge alert");
    require(aps380_hud::parse(message(2,0).c_str(),123,frame)&&frame.value[1]==2,"stale state");
    require(!aps380_hud::parse(message().c_str(),999,frame),"wrong game PID rejected");
    require(!aps380_hud::parse(message(9).c_str(),123,frame),"bad status rejected");
    require(!aps380_hud::parse((message()+" extra").c_str(),123,frame),"trailing fields rejected");
    require(!aps380_hud::parse("APS380HUD2 123 456 1 trial nan",123,frame),"nonfinite/truncated rejected");
    require(!aps380_hud::parse(message().replace(0,10,"APS380HUD1").c_str(),123,frame),"old sign convention rejected");

    // Compact overlay: driving essentials only; prototype limits, static cell/derating text never shown.
    double v[aps380_hud::COUNT]={};
    v[2]=2;v[4]=123.46;v[5]=45;v[6]=0;v[11]=85.2;v[14]=-4.2;v[15]=-2;v[16]=2;v[17]=1;v[21]=2.1;
    auto joined=[](const aps380_hud::Overlay &o){std::string s;for(int i=0;i<o.count;++i)s+=std::string(o.line[i])+'\n';return s;};
    auto has=[](const std::string &s,const char *t){return s.find(t)!=std::string::npos;};
    std::string live=joined(aps380_hud::overlay(1,true,v));
    require(has(live,"LIVE")&&has(live,"Speed 123.5 km/h"),"live overlay shows speed");
    require(has(live,"Accel  45%  Brake   0%"),"live overlay shows pedals");
    require(has(live,"Motor  +85.2 kW  DRIVE"),"live overlay shows propulsion");
    v[11]=-20;require(has(joined(aps380_hud::overlay(1,true,v)),"Motor  -20.0 kW  REGEN"),"regeneration labelled");
    v[11]=0;require(has(joined(aps380_hud::overlay(1,true,v)),"COAST"),"zero motor power labelled coast");
    require(has(live,"Battery details: host dashboard"),"pointer to host dashboard");
    for (int status=0;status<=5;++status) for (int frameSeen=0;frameSeen<2;++frameSeen) {
        aps380_hud::Overlay o=aps380_hud::overlay(status,frameSeen!=0,v);
        std::string s=joined(o);
        require(o.count<=aps380_hud::Overlay::MAX_LINES,"overlay line budget");
        require(!has(s,"NOT CONNECTED")&&!has(s,"derating")&&!has(s,"Bounds")&&!has(s,"LIMIT")&&
                !has(s,"CELL")&&!has(s,"Limit use")&&!has(s,"SOC"),"no static cell, derating or prototype text");
    }
    for (int status:{0,2,3,4,5}) {
        std::string s=joined(aps380_hud::overlay(status,true,v));
        require(!has(s,"km/h")&&!has(s,"kW")&&has(s,"values hidden")&&has(s,aps380_hud::statusName(status)),
                "non-live frame hides values");
    }
    require(has(joined(aps380_hud::overlay(0,false,v)),"Start the live Python receiver."),"no frame prompt");
    require(std::string(aps380_hud::statusName(9))=="INVALID","unknown status name");
    std::cout<<checks<<" HUD feedback checks passed\n";
}
