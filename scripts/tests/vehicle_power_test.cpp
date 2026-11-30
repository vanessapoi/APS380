/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef WIN32
#define WIN32
#endif
#include "../../external/torcs-1.3.10/src/modules/simu/simuv2/aps380_live.h"
#include "../../external/torcs-1.3.10/src/modules/simu/simuv2/aps380_ev.h"
#include <iostream>
#include <cstdlib>
static int checks=0;
static void require(bool value,const char *name) {
    if(!value){std::cerr<<"FAILED: "<<name<<'\n';exit(1);} ++checks;
}
int main() {
    const aps380::EvParameters p={404,202000,60000,100,.92,.85,300,50000,355,62.5,.05};
    for(double f: {1.,.7,.5,.2,0.}) {
        auto launch=aps380::electricStep(p,40000,0,0,1,.002,true,0,f);
        auto fast=aps380::electricStep(p,40000,1000,35,1,.002,true,0,f);
        require(std::fabs(launch.torque-404*f)<1e-9,"matched launch torque scales");
        require(std::fabs(fast.shaftPower-202000*f)<1e-8,"matched-speed delivered power scales");
        require(std::fabs(fast.packPower-(fast.shaftPower/.92+300))<1e-8,"energy accounting uses derated work");
        auto regen=aps380::electricStep(p,40000,1000,35,0,.002,true,0,f);
        require(regen.shaftPower==-60000 && regen.packPower==-50700,"regen unchanged");
        auto reverse=aps380::electricStep(p,40000,-1000,35,1,.002,true,0,f);
        require(reverse.shaftPower==aps380::electricStep(p,40000,-1000,35,1,.002,true).shaftPower,"reverse negative work unchanged");
        require(aps380::electricStep(p,40000,1000,35,1,.002,true,1,f).torque==0,"friction brake override unchanged");
    }
    for(double throttle:{0.,.05,.051,.3,1.}) {
        auto a=aps380::electricStep(p,40000,800,25,throttle,.002,true);
        auto b=aps380::electricStep(p,40000,800,25,throttle,.002,true,0,1.);
        require(a.torque==b.torque && a.packPower==b.packPower && a.energyWh==b.energyWh,"disabled/default unity identity");
    }
    aps380_power::Limit a;
    require(a.apply(10)==1,"disabled defaults to unity");a.enable();
    require(a.apply(10)==0,"opt-in waiting starts at zero");
    require(!a.receive("APS380POWER1 old 0 10 .7 1","race",10),"wrong session ignored");
    require(a.receive("APS380POWER1 race 0 10 .7 1","race",10),"initial reset accepted");
    require(a.apply(10.1)==.7,"valid fraction applied");
    require(!a.receive("APS380POWER1 race 0 10.2 1 0","race",10.2),"duplicate ignored");
    require(a.apply(10.51)==0 && a.fault,"expiry latches zero");
    require(!a.receive("APS380POWER1 race 1 10.52 1 0","race",10.52),"ordinary heartbeat cannot recover");
    require(!a.receive("APS380POWER1 race 2 10.50 1 1","race",10.53),"pre-fault reset cannot recover");
    require(a.receive("APS380POWER1 race 3 10.54 .5 1","race",10.54),"explicit new reset recovers");
    require(a.apply(10.54)==.5,"recovery applies new fraction");
    require(!a.receive("APS380POWER1 race 4 11.1 1 0","race",11.1) && a.apply(11.1)==0,"late heartbeat cannot hide stale interval");
    for(const char *bad:{"nan","inf","-0.1","1.1",".7 0 junk"}) {
        aps380_power::Limit b;b.enable();
        std::string msg=std::string("APS380POWER1 race 0 12 ")+bad+" 1";
        require(!b.receive(msg,"race",12) && b.fault && b.apply(12)==0,"malformed/nonfinite feedback fails closed");
    }
    aps380_power::Limit b;b.enable();
    require(!b.receive("APS380POWER1 race 0 11 .5 1","race",12),"old timestamp rejected");
    require(!b.receive("APS380POWER1 race 1 13 .5 1","race",12),"future timestamp rejected");
    // Version 2: the measured cell SOC travels with the fraction (cell-based battery state).
    {
        aps380_power::Limit c;c.enable();
        require(c.receive("APS380POWER1 race 0 20 .6 1","race",20) && !c.socValid,"v1 still accepted, carries no SOC");
        require(c.receive("APS380POWER2 race 1 20.02 .6 0 .4321","race",20.02),"v2 accepted");
        require(c.socValid && c.soc==.4321 && c.socStamp==20.02 && c.apply(20.02)==.6,"v2 SOC kept, fraction unchanged");
        require(!c.receive("APS380POWER2 race 1 20.03 .6 0 .30","race",20.03) && c.soc==.4321,"replayed SOC ignored");
        require(!c.receive("APS380POWER2 race 2 20.0 .6 0 .30","race",20.4) && c.soc==.4321,"stale-timestamped SOC ignored");
        aps380_power::Limit d;d.enable();
        require(d.receive("APS380POWER2 race 0 30 .5 1 .5","race",30),"v2 initial reset");
        require(d.apply(30.6)==0 && d.fault && std::string(d.status)=="FAULT_STALE","v2 keeps FAULT_STALE");
        require(!d.receive("APS380POWER2 race 1 30.61 .5 0 .25","race",30.61) && d.apply(30.61)==0,"latched: no propulsion");
        require(d.socValid && d.soc==.25,"latched: SOC still follows the latest valid measurement");
        require(d.receive("APS380POWER2 race 2 30.62 .5 1 .24","race",30.62) && d.apply(30.62)==.5,"RESET POWER recovers v2");
        for(const char *bad:{"nan","inf","-0.01","1.01","","0.5 junk"}) {
            aps380_power::Limit e;e.enable();
            std::string msg=std::string("APS380POWER2 race 0 40 .5 1 ")+bad;
            require(!e.receive(msg,"race",40) && e.fault && !e.socValid && e.apply(40)==0,"invalid v2 SOC fails closed");
        }
        aps380_power::Limit f;f.enable();
        require(!f.receive("APS380POWER3 race 0 50 .5 1 .5","race",50) && f.fault,"v3 rejected without the charge opt-in");
    }
    {
        // Versions 3/4: opt-in charge availability (charge-side SOP). Same acceptance, expiry and latch rules.
        aps380_power::Limit n;
        require(n.applyCharge(60)==1,"charge availability defaults to unity (feature off)");
        n.enableCharge();
        require(!n.chargeEnabled && n.applyCharge(60)==1,"charge opt-in needs the power limiter");
        n.enable();require(n.applyCharge(60)==1,"power limiter alone keeps regeneration unchanged");
        aps380_power::Limit g;g.enable();g.enableCharge();
        require(g.applyCharge(60)==0 && g.apply(60)==0,"charge opt-in: waiting -> no regeneration, no propulsion");
        require(g.receive("APS380POWER3 race 0 60 .6 1 .35","race",60),"v3 initial reset accepted");
        require(g.apply(60.01)==.6 && g.applyCharge(60.01)==.35,"v3 fraction and charge availability applied");
        require(g.receive("APS380POWER4 race 1 60.02 .6 0 .91 .1","race",60.02),"v4 accepted");
        require(g.socValid && g.soc==.91 && g.applyCharge(60.02)==.1,"v4 carries SOC and charge availability");
        require(!g.receive("APS380POWER4 race 1 60.03 .6 0 .91 1","race",60.03) && g.applyCharge(60.03)==.1,
                "replayed charge availability ignored");
        require(g.applyCharge(60.6)==0 && g.apply(60.6)==0 && std::string(g.status)=="FAULT_STALE","stale: charge 0");
        require(!g.receive("APS380POWER3 race 2 60.61 .6 0 1","race",60.61) && g.applyCharge(60.61)==0,
                "latched: heartbeat cannot restore charging");
        require(g.receive("APS380POWER3 race 3 60.62 .6 1 .8","race",60.62) && g.applyCharge(60.62)==.8,
                "RESET recovers charge availability");
        aps380_power::Limit h;h.enable();h.enableCharge();
        require(!h.receive("APS380POWER1 race 0 70 .6 1","race",70) && h.fault && h.applyCharge(70)==0,
                "charge opt-in: a v1 packet (no charge field) fails closed");
        aps380_power::Limit i2;i2.enable();i2.enableCharge();
        require(!i2.receive("APS380POWER2 race 0 70 .6 1 .5","race",70) && i2.fault,"charge opt-in: v2 fails closed");
        for(const char *bad:{"nan","inf","-0.01","1.01","","0.5 junk"}) {
            aps380_power::Limit e;e.enable();e.enableCharge();
            std::string msg=std::string("APS380POWER3 race 0 80 .5 1 ")+bad;
            require(!e.receive(msg,"race",80) && e.fault && e.applyCharge(80)==0 && e.apply(80)==0,
                    "invalid charge availability fails closed");
        }
        aps380_power::Limit j;j.enable();j.enableCharge();
        require(j.receive("APS380POWER3 race 0 90 .4 1 .5","race",90),"charge set");
        j.trip("FAULT_INVALID",90.1);
        require(j.applyCharge(90.1)==0,"trip clears charge availability");
    }
    {
        // Cell mode needs both opt-ins; the SOC accessor is false without APS380_CELL_SOC=1.
        _putenv_s("APS380_MOCK_POWER_LIMIT","1");_putenv_s("APS380_LIVE_PORT","");_putenv_s("APS380_CELL_SOC","");
        aps380_live::init(1);double soc=-1;
        require(!aps380_live::cellSocMode() && !aps380_live::batterySoc(0,soc),"cell mode off by default");
        _putenv_s("APS380_CELL_SOC","1");_putenv_s("APS380_MOCK_POWER_LIMIT","");aps380_live::init(1);
        require(!aps380_live::cellSocMode(),"cell mode requires the power limiter opt-in");
        _putenv_s("APS380_CELL_SOC","");aps380_live::close();
    }
    _putenv_s("APS380_MOCK_POWER_LIMIT","1");_putenv_s("APS380_LIVE_PORT","");
    aps380_live::init(1);
    require(aps380_live::propulsionLimit(0)==0,"explicit mode without a channel fails closed");
    // Exercise real UDP routing on loopback; no physical devices.
    aps380_platform::startup();
    SOCKET peer=socket(AF_INET,SOCK_DGRAM,IPPROTO_UDP);sockaddr_in address={};
    address.sin_family=AF_INET;address.sin_addr.s_addr=htonl(INADDR_LOOPBACK);
    bind(peer,(sockaddr*)&address,sizeof(address));int len=sizeof(address);
    getsockname(peer,(sockaddr*)&address,&len);
    char port[20];sprintf(port,"%d",ntohs(address.sin_port));
    _putenv_s("APS380_LIVE_PORT",port);_putenv_s("APS380_MOCK_POWER_LIMIT","1");
    aps380_live::init(1);aps380_live::send(0,"test");
    char packet[4096];sockaddr_in native={};len=sizeof(native);
    int count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0,"native telemetry establishes return endpoint");
    std::string command="APS380POWER1 "+aps380_live::streams[0].id+" 0 ";
    char value[100];sprintf(value,"%.9f .2 1",aps380_live::clockSeconds());command+=value;
    sendto(peer,command.c_str(),(int)command.size(),0,(sockaddr*)&native,sizeof(native));
    for(int i=0;i<20 && !aps380_live::streams[0].power.active;++i){aps380_live::pollPower();Sleep(1);}
    require(aps380_live::propulsionLimit(0)==.2,"UDP command reaches native propulsion state");
    SOCKET other=socket(AF_INET,SOCK_DGRAM,IPPROTO_UDP);
    std::string bad="invalid";sendto(other,bad.c_str(),(int)bad.size(),0,(sockaddr*)&native,sizeof(native));
    Sleep(2);aps380_live::pollPower();
    require(aps380_live::propulsionLimit(0)==.2,"wrong UDP endpoint ignored");
    closesocket(other);aps380_live::close();
    // Cell mode over loopback: a v2 packet sets the battery SOC and the telemetry echoes it.
    _putenv_s("APS380_CELL_SOC","1");aps380_live::init(1);aps380_live::send(0,"test");
    len=sizeof(native);count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0 && std::string(packet,count).find("\"cell_soc_mode\":true,\"battery_soc\":null")!=std::string::npos,
            "echo before the first cell SOC is null");
    command="APS380POWER2 "+aps380_live::streams[0].id+" 0 ";
    sprintf(value,"%.9f .3 1 .1875",aps380_live::clockSeconds());command+=value;
    sendto(peer,command.c_str(),(int)command.size(),0,(sockaddr*)&native,sizeof(native));
    for(int i=0;i<20 && !aps380_live::streams[0].power.socValid;++i){aps380_live::pollPower();Sleep(1);}
    double cell=-1;
    require(aps380_live::cellSocMode() && aps380_live::batterySoc(0,cell) && cell==.1875,"v2 SOC reaches the simulator");
    require(aps380_live::propulsionLimit(0)==.3,"v2 fraction applied");
    aps380_live::send(0,"test");len=sizeof(native);count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0 && std::string(packet,count).find("\"battery_soc\":0.187500000")!=std::string::npos,
            "telemetry echoes the cell SOC used");
    aps380_live::close();
    // Charge limit over loopback: APS380_CHARGE_LIMIT=1 needs v3/v4 packets and echoes the availability.
    _putenv_s("APS380_CHARGE_LIMIT","1");aps380_live::init(1);
    require(aps380_live::chargeLimit(0)==0,"charge limit on: no regeneration before the first packet");
    aps380_live::send(0,"test");len=sizeof(native);count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0 && std::string(packet,count).find("\"charge_enabled\":true")!=std::string::npos,"echo: charge enabled");
    command="APS380POWER4 "+aps380_live::streams[0].id+" 0 ";
    sprintf(value,"%.9f .3 1 .85 .25",aps380_live::clockSeconds());command+=value;
    sendto(peer,command.c_str(),(int)command.size(),0,(sockaddr*)&native,sizeof(native));
    for(int i=0;i<20 && !aps380_live::streams[0].power.active;++i){aps380_live::pollPower();Sleep(1);}
    require(aps380_live::propulsionLimit(0)==.3 && aps380_live::chargeLimit(0)==.25,"v4 reaches propulsion and charge");
    aps380_live::send(0,"test");len=sizeof(native);count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0 && std::string(packet,count).find("\"charge_applied\":0.250000000")!=std::string::npos,
            "telemetry echoes the applied charge availability");
    aps380_live::close();_putenv_s("APS380_CHARGE_LIMIT","");_putenv_s("APS380_CELL_SOC","");
    aps380_live::init(1);
    require(aps380_live::chargeLimit(0)==1,"charge limit off: regeneration unchanged");
    aps380_live::send(0,"test");len=sizeof(native);count=recvfrom(peer,packet,sizeof(packet),0,(sockaddr*)&native,&len);
    require(count>0 && std::string(packet,count).find("\"charge_enabled\":false")!=std::string::npos,"echo: charge disabled");
    aps380_live::close();closesocket(peer);aps380_platform::cleanup();
    _putenv_s("APS380_CELL_SOC","");
    _putenv_s("APS380_MOCK_POWER_LIMIT","");_putenv_s("APS380_LIVE_PORT","");
    std::cout<<checks<<" vehicle power checks passed\n";
}
