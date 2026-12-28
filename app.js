// ===== Thai Re-entry Predictor app.js v5.2 Unified TLE/OMM =====
// หมายเหตุ: ผลลัพธ์เป็นการประมาณจากข้อมูล TLE สาธารณะ ไม่ใช่การพยากรณ์ระดับปฏิบัติการ
const DAY=86400000,HOUR=3600000;
const API_BASE_URL='https://thai-reentry-predictor-api.onrender.com';
const MU_A=42241.1;            // กม. : a = MU_A / n^(2/3)  (n = รอบ/วัน)
const RE_KM=6378.137;
const REENTRY_ALT=120;         // กม. ระดับที่ถือว่าเข้าสู่ชั้นบรรยากาศหนาแน่น (entry interface)
const REBOOST_KM=0.8;          // ความสูงเพิ่มขึ้นเกินนี้ระหว่าง TLE ติดกัน = ถือว่ามีการเร่งวงโคจร
const MIN_REAL_TLE=4;          // จำนวน TLE จริงขั้นต่ำที่ใช้ฟิตแนวโน้ม
const estAlt=mm=>MU_A/Math.pow(mm,2/3)-RE_KM;
const REENTRY_MM=Math.pow(MU_A/(REENTRY_ALT+RE_KM),1.5); // ≈16.57 รอบ/วัน

// ---------- API ----------
const PROXIES=[u=>u,u=>'https://api.codetabs.com/v1/proxy/?quest='+encodeURIComponent(u),u=>'https://api.allorigins.win/raw?url='+encodeURIComponent(u)];
let proxyPref=0;
// accept(text) ต้องคืนค่า true จึงจะถือว่าข้อมูลใช้ได้ (กัน proxy ส่งข้อมูลเพี้ยน)
async function fetchText(url,ms,accept){
  const order=[0,1,2].map(i=>(proxyPref+i)%3);let err;
  for(const idx of order){
    const c=new AbortController();const t=setTimeout(()=>c.abort(),ms||8000);
    try{
      const r=await fetch(PROXIES[idx](url),{signal:c.signal});
      if(!r.ok){err=new Error('HTTP '+r.status);continue;}
      const txt=await r.text();
      if(accept&&!accept(txt)){err=new Error('ข้อมูลไม่ถูกต้อง');continue;}
      proxyPref=idx;return txt;
    }catch(e){err=e;}finally{clearTimeout(t);}
  }
  throw err||new Error('fetch fail');
}
function tleChecksumOK(line){let s=0;for(let i=0;i<68;i++){const ch=line[i];if(ch>='0'&&ch<='9')s+=+ch;else if(ch==='-')s++;}return s%10===parseInt(line[68],10);}
function validTLE(l1,l2,id){
  return !!(l1&&l2&&l1.length>=69&&l2.length>=69&&l1[0]==='1'&&l2[0]==='2'&&tleChecksumOK(l1)&&tleChecksumOK(l2)
    &&parseInt(l1.substring(2,7),10)===parseInt(id,10)&&parseInt(l2.substring(2,7),10)===parseInt(id,10));
}
function parseTLEEpoch(l1){const s=l1.substring(18,32);const yy=parseInt(s.substring(0,2),10);const y=yy>56?1900+yy:2000+yy;const d=parseFloat(s.substring(2));return Date.UTC(y,0,1)+(d-1)*DAY;}
function parseTLEBulk(text,id){
  const L=text.split('\n').map(l=>l.trim()).filter(Boolean);const out=[];
  for(let i=0;i<L.length-1;i++){
    if(L[i].startsWith('1 ')&&L[i+1].startsWith('2 ')&&validTLE(L[i],L[i+1],id)){
      const nm=(i>0&&!L[i-1].startsWith('1 ')&&!L[i-1].startsWith('2 '))?L[i-1]:'UNKNOWN';
      out.push({name:nm,line1:L[i],line2:L[i+1],epoch:parseTLEEpoch(L[i])});
    }
  }
  out.sort((a,b)=>a.epoch-b.epoch);
  const seen=new Set();return out.filter(o=>{const k=Math.round(o.epoch/HOUR);if(seen.has(k))return false;seen.add(k);return true;});
}
const HKEY=id=>'reentry_hist_'+id,CKEY=id=>'reentry_cache_'+id;
const CONFIRMED_KEY='deorbit_reentry_confirmed_v1';
let confirmedObjects={};try{confirmedObjects=JSON.parse(localStorage.getItem(CONFIRMED_KEY))||{};}catch(e){}
function isManuallyConfirmed(id){return !!confirmedObjects[String(id)];}
function saveConfirmed(id,v){confirmedObjects[String(id)]=v;try{localStorage.setItem(CONFIRMED_KEY,JSON.stringify(confirmedObjects));}catch(e){} }
function loadLocalHist(id){try{return JSON.parse(localStorage.getItem(HKEY(id)))||[];}catch(e){return[];}}
function saveLocalHist(id,arr){try{localStorage.setItem(HKEY(id),JSON.stringify(arr.slice(-200)));}catch(e){}}
function collectTLE(id,tle){const arr=loadLocalHist(id);if(!arr.some(x=>Math.abs(x.epoch-tle.epoch)<HOUR)){arr.push(tle);arr.sort((a,b)=>a.epoch-b.epoch);saveLocalHist(id,arr);}return arr;}
function collectCatalogRecord(id,record){
  const arr=loadLocalHist(id);
  const epoch=Number(record.epoch);
  if(!Number.isFinite(epoch))throw new Error('OMM Epoch ไม่ถูกต้อง');
  const index=arr.findIndex(x=>Math.abs(Number(x.epoch)-epoch)<HOUR);
  if(index>=0)arr[index]=Object.assign({},arr[index],record,{epoch:epoch});
  else arr.push(Object.assign({},record,{epoch:epoch}));
  arr.sort((a,b)=>a.epoch-b.epoch);
  saveLocalHist(id,arr);
  return arr;
}
function loadCache(id){try{return JSON.parse(localStorage.getItem(CKEY(id)));}catch(e){return null;}}
function saveCache(id,tle){try{localStorage.setItem(CKEY(id),JSON.stringify({t:Date.now(),tle:tle}));}catch(e){}}
async function fetchTLE(id){
  const apiBase=API_BASE_URL;
  let tleCandidate=null;
  try{
    const response=await fetch(apiBase+'/api/v1/tle/'+encodeURIComponent(id),{headers:{'Accept':'application/json'}});
    if(response.ok){
      const data=await response.json();
      if(Number(data.norad_id)===Number(id)&&validTLE(data.line1,data.line2,id)){
        tleCandidate={name:data.name||('NORAD '+id),line1:data.line1,line2:data.line2,
          epoch:parseTLEEpoch(data.line1),source:data.source||'Space-Track GP OMM',source_url:data.source_url||''};
      }
    }
  }catch(e){console.warn('Space-Track TLE export unavailable:',e.message);}
  try{
    const response=await fetch(apiBase+'/api/v1/omm/'+encodeURIComponent(id),{headers:{'Accept':'application/json'}});
    if(response.ok){
      const data=await response.json(),ex=data.tle_export;
      if(Number(data.catalog_id)===Number(id)&&ex&&validTLE(ex.line1,ex.line2,id)){
        const ommCandidate={name:data.name||('NORAD '+id),line1:ex.line1,line2:ex.line2,
          epoch:parseTLEEpoch(ex.line1),source:data.source||'Space-Track GP OMM',source_url:data.source_url||'',
          omm_fields:data.omm_fields||null,format:'OMM+TLE'};
        if(!tleCandidate||ommCandidate.epoch>tleCandidate.epoch)tleCandidate=ommCandidate;
        else if(Math.abs(ommCandidate.epoch-tleCandidate.epoch)<1000){
          tleCandidate.omm_fields=ommCandidate.omm_fields;tleCandidate.format='OMM+TLE';
        }
      }
    }
  }catch(e){console.warn('Space-Track OMM unavailable:',e.message);}
  if(tleCandidate){
    collectCatalogRecord(id,tleCandidate);saveCache(id,tleCandidate);return tleCandidate;
  }
  throw new Error('ไม่พบ OMM/TLE ที่ผ่านการตรวจสอบจาก Space-Track สำหรับ NORAD '+id+' หรือยังไม่ได้ตั้งค่า Space-Track credentials บน Backend');
}
// ประวัติวงโคจรสะสมจากข้อมูล GP OMM ที่ดึงผ่าน Space-Track Backend
async function fetchTLEHistory(id,days,ttl){
  const c=loadCache(id);let cur=null,offline=false;
  if(c&&c.tle&&Date.now()-c.t<ttl)cur=c.tle;
  else{
    try{cur=await fetchTLE(id);}
    catch(e){if(c&&c.tle&&Date.now()-c.t<3*DAY){cur=c.tle;offline=true;}else throw e;}
  }
  const all=collectTLE(id,cur);
  const cut=Date.now()-days*DAY;
  const hist=all.filter(x=>x.epoch>=cut&&x.line1&&x.line2);
  return{history:hist.length?hist:[cur],latest:cur,source:offline?'offline':'live',count:hist.length};
}
async function fetchSpaceWeather(){
  try{
    const d=JSON.parse(await fetchText('https://services.swpc.noaa.gov/json/planetary_k_index_1m.json',5000));
    const l=d[d.length-1];
    const v=Array.isArray(l)?parseFloat(l[1]):parseFloat(l.kp_index!=null?l.kp_index:(l.estimated_kp!=null?l.estimated_kp:l.kp));
    return{kp:isFinite(v)?v:null};
  }catch(e){return{kp:null};}
}

// ---------- ORBIT HELPERS ----------
const exMM=l2=>parseFloat(l2.substring(52,63));
const exInc=l2=>parseFloat(l2.substring(8,16));
const exEcc=l2=>parseFloat('0.'+l2.substring(26,33).trim());
function exBStar(l1){try{const s=l1.substring(53,61).trim();if(!s)return 0;const exp=parseInt(s.slice(-2),10);const man=parseInt(s.slice(0,-2),10)/1e5;if(!isFinite(exp)||!isFinite(man))return 0;return man*Math.pow(10,exp);}catch(e){return 0;}}

// ---------- DECAY MODEL ----------
// ความสูงสเกลของความหนาแน่นบรรยากาศ H(h) โดยประมาณ (กม.) — ขึ้นกับกิจกรรมดวงอาทิตย์ จึงใส่ใน uncertainty
const H_TAB=[[120,15],[150,25],[200,33],[300,45],[400,57],[500,68],[600,80],[800,110],[1500,200]];
function scaleH(h){
  if(h<=H_TAB[0][0])return H_TAB[0][1];
  for(let i=0;i<H_TAB.length-1;i++){if(h<=H_TAB[i+1][0]){const f=(h-H_TAB[i][0])/(H_TAB[i+1][0]-H_TAB[i][0]);return H_TAB[i][1]+(H_TAB[i+1][1]-H_TAB[i][1])*f;}}
  return H_TAB[H_TAB.length-1][1];
}
// สมมติ dh/dt = -r0·exp(-(h-h0)/H)  ⇒  exp((h-hL)/H) = 1 + s·x   (x = วันย้อนหลังจากจุดล่าสุด, s = r0/H)
// ฟิตค่า s จากข้อมูลจริง แล้วหาเวลาที่ h ลงถึง REENTRY_ALT :  t = (1 - exp(-(hL-h_end)/H)) / s
function scaleHeightFit(w,opt){
  const last=w[w.length-1],H=scaleH(last.h);
  const pts=w.filter(p=>p.h-last.h<=2.5*H);
  if(pts.length<opt.minPts)return null;
  const drop=pts[0].h-last.h;
  if(drop<0.1)return null;
  let sy=0,sx=0;
  for(const p of pts){const x=(last.t-p.t)/DAY;if(x<=0)continue;sy+=Math.exp((p.h-last.h)/H)-1;sx+=x;}
  if(sx<=0)return null;
  const s=sy/sx; // น้ำหนัก 1/x : จุดใกล้ปัจจุบันมีผลมากกว่า
  if(!(s>1e-9))return null;
  let tDays=last.h<=REENTRY_ALT?0:(1-Math.exp(-(last.h-REENTRY_ALT)/H))/s;
  let ss=0,k=0;
  for(const p of pts){const x=(last.t-p.t)/DAY;if(x<=0)continue;const hp=last.h+H*Math.log(1+s*x);ss+=(hp-p.h)**2;k++;}
  const rms=k?Math.sqrt(ss/k):0;
  const relU=0.25+(pts.length<6?0.1:0)+Math.min(0.3,rms/Math.max(0.2,drop));
  return{t:tDays*DAY,time:last.t+tDays*DAY,rms:rms,drop:drop,nPts:pts.length,H:H,uncertainty:Math.max(3*HOUR,tDays*DAY*relU)};
}
// ตารางหยาบ ใช้เฉพาะตอนยังไม่มีประวัติ TLE จริงพอ
function estRemainingDays(alt,bstar){
  const pts=[[150,0.5],[180,1.5],[200,4],[220,8],[250,25],[300,90],[350,270],[400,730],[450,1825],[500,3650],[600,9125],[800,20000]];
  let days=20000;
  if(alt<=pts[0][0])days=pts[0][1];
  else{for(let i=0;i<pts.length-1;i++){if(alt<=pts[i+1][0]){const f=(alt-pts[i][0])/(pts[i+1][0]-pts[i][0]);days=pts[i][1]+(pts[i+1][1]-pts[i][1])*f;break;}}}
  const bs=Math.max(Math.abs(bstar),1e-5);
  return days*Math.min(5,Math.max(0.2,1e-3/bs));
}
function predictReentry(res,weather){
  const hist=res.history,last=hist[hist.length-1];
  const kp=weather&&weather.kp!=null?weather.kp:null;
  const base={inclination:exInc(last.line2),bstar:exBStar(last.line1),ecc:exEcc(last.line2),currentAltitude:estAlt(exMM(last.line2)),
    tleAge:(Date.now()-last.epoch)/HOUR,nPts:hist.length,kp:kp,models:[]};
  if(base.ecc>0.1)return Object.assign(base,{status:'unsupported',note:'วงโคจรรีมาก (e='+base.ecc.toFixed(2)+') โมเดลนี้ไม่รองรับ'});
  const ser=hist.map(h=>({t:h.epoch,h:estAlt(exMM(h.line2))}));
  const w=ser.filter(p=>p.t>=last.epoch-30*DAY);
  // ตรวจการเร่งวงโคจร (ความสูงเพิ่มขึ้นผิดธรรมชาติ)
  for(let i=1;i<w.length;i++){
    if(w[i].h-w[i-1].h>REBOOST_KM)return Object.assign(base,{status:'maneuver',note:'🛰️ ตรวจพบการเร่งวงโคจร (ความสูงเพิ่มขึ้น '+(w[i].h-w[i-1].h).toFixed(1)+' กม.) → ไม่ใช่การตกตามธรรมชาติ'});
  }
  if(w.length<MIN_REAL_TLE){
    const days=estRemainingDays(base.currentAltitude,base.bstar);
    return Object.assign(base,{status:'estimate',method:'table',days:days,
      rangeLo:last.epoch+days*0.4*DAY,rangeHi:last.epoch+days*2.5*DAY,time:last.epoch+days*DAY,
      horizonDays:(last.epoch+days*DAY-Date.now())/DAY,quality:15,
      note:'ยังมี TLE จริงเพียง '+w.length+'/'+MIN_REAL_TLE+' ชุด → แสดงเป็นช่วงประมาณจากตารางทั่วไป ใช้ตัดสินใจไม่ได้ (เปิดแอปสะสมข้อมูลต่อเนื่อง)'});
  }
  const lng=scaleHeightFit(w,{minPts:MIN_REAL_TLE});
  const wS=w.filter(p=>last.epoch-p.t<=3*DAY).slice(-5);
  const sht=wS.length>=3?scaleHeightFit(wS,{minPts:3}):null;
  const ms=[];
  if(lng)ms.push({name:'scale-height (ยาว, '+lng.nPts+' จุด)',r:lng,wt:1});
  if(sht&&(!lng||sht.t<5*DAY))ms.push({name:'scale-height (สั้น, '+sht.nPts+' จุด)',r:sht,wt:lng?1.5:1});
  if(!ms.length){
    if(last.epoch-w[0].t>=2*DAY)return Object.assign(base,{status:'stable',note:'ไม่พบการสลายตัวที่วัดได้ในข้อมูลที่มี (อาจควบคุมวงโคจร หรืออยู่สูงมาก)'});
    const days=estRemainingDays(base.currentAltitude,base.bstar);
    return Object.assign(base,{status:'estimate',method:'table',days:days,rangeLo:last.epoch+days*0.4*DAY,rangeHi:last.epoch+days*2.5*DAY,time:last.epoch+days*DAY,
      horizonDays:(last.epoch+days*DAY-Date.now())/DAY,quality:15,note:'ช่วงข้อมูลยังสั้นเกินไปที่จะวัดแนวโน้ม → แสดงเป็นช่วงประมาณ'});
  }
  let tw=0,tt=0;ms.forEach(m=>{tw+=m.wt;tt+=m.r.time*m.wt;});
  const time=tt/tw;
  const times=ms.map(m=>m.r.time);
  const spread=ms.length>1?Math.max(...times)-Math.min(...times):0;
  let unc=Math.max(...ms.map(m=>m.r.uncertainty),spread*0.5,3*HOUR);
  if(kp!=null&&kp>=5)unc*=1.25;
  const primary=ms[0].r;
  const tRel=Math.max(HOUR,time-last.epoch);
  let q=25+Math.min(30,primary.nPts*3)+15*(1-Math.min(1,primary.rms/(0.5*primary.drop+0.3)))+(ms.length>1?15*(1-Math.min(1,spread/Math.max(HOUR,tRel*0.5))):7);
  const hd=(time-Date.now())/DAY;
  q*=hd>365?0.5:hd>45?0.7:hd>7?0.9:1;
  q=Math.max(5,Math.min(90,q));
  return Object.assign(base,{status:'ok',method:'scale-height',time:time,uncertainty:unc,quality:q,horizonDays:hd,
    models:ms.map(m=>({name:m.name})),spread:spread});
}

// ---------- LEARNING (บันทึกผลจริง → สถิติความแม่นยำ ไม่ปรับโมเดลอัตโนมัติ) ----------
class Learning{
  constructor(){try{this.d=JSON.parse(localStorage.getItem('reentry_learn'))||this.blank();}catch(e){this.d=this.blank();}if(!Array.isArray(this.d.predictions))this.d=this.blank();}
  blank(){return{predictions:[]};}
  save(){try{localStorage.setItem('reentry_learn',JSON.stringify(this.d));}catch(e){}}
  record(id,p){
    const now=Date.now();
    for(let i=this.d.predictions.length-1;i>=0;i--){
      const x=this.d.predictions[i];
      if(x.noradId==id&&x.status==='pending'){
        if(now-x.timestamp<6*HOUR){x.predictedTime=p.time;x.quality=p.quality;x.uncertainty=p.uncertainty;x.timestamp=now;this.save();return;}
        break;
      }
    }
    this.d.predictions.push({noradId:String(id),predictedTime:p.time,quality:p.quality,uncertainty:p.uncertainty,timestamp:now,status:'pending',actualTime:null,error:null});
    if(this.d.predictions.length>300)this.d.predictions.shift();
    this.save();
  }
  recordActual(id,actual){
    let n=0;
    this.d.predictions.forEach(p=>{
      if(p.noradId==id&&p.status==='pending'){p.status='matched';p.actualTime=actual;p.error=actual-p.predictedTime;p.lead=actual-p.timestamp;n++;}
    });
    this.save();return n;
  }
  pendingIds(){return Array.from(new Set(this.d.predictions.filter(p=>p.status==='pending').map(p=>p.noradId)));}
  stats(){
    const m=this.d.predictions.filter(p=>p.status==='matched'&&p.error!=null);
    const objs=new Set(m.map(p=>p.noradId)).size;
    const inside=m.length?m.filter(p=>Math.abs(p.error)<=(p.uncertainty||0)).length/m.length*100:0;
    const buckets=[['<1 วัน',0,DAY],['1–7 วัน',DAY,7*DAY],['>7 วัน',7*DAY,1e15]].map(b=>{
      const s=m.filter(p=>p.lead>=b[1]&&p.lead<b[2]);
      return{label:b[0],n:s.length,mae:s.length?s.reduce((a,p)=>a+Math.abs(p.error),0)/s.length/HOUR:null};
    });
    return{matched:m.length,objects:objs,pending:this.pendingIds().length,inside:inside,buckets:buckets,progress:Math.min(100,objs/10*100)};
  }
  history(){return this.d.predictions.slice(-20).reverse();}
  clear(){this.d=this.blank();this.save();}
}
const LS=new Learning();

// ---------- STATE ----------
let watchlist=[];try{watchlist=JSON.parse(localStorage.getItem('reentry_watch'))||[];}catch(e){watchlist=[];}
let summaries={},lastWeather={kp:null};
let curNorad=localStorage.getItem('lastNorad')||'25544';
let map=null,orbitGroup=null,decayChart=null,rateChart=null,probChart=null,tileFailed=false,lastMapObj=null;
let simMap=null,simLayer=null;
let refreshing=false,pendingRefresh=false,lastManual=0;
function saveWatch(){try{localStorage.setItem('reentry_watch',JSON.stringify(watchlist.slice(0,10)));}catch(e){}}
function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function addToWatch(id){
  id=String(parseInt(id,10));
  if(!/^\d{1,6}$/.test(id)||Number(id)<1||Number(id)>999999){toast('NORAD ID ต้องเป็นตัวเลข 1–999999');return false;}
  if(watchlist.length>=10&&!watchlist.includes(id)){toast('ติดตามได้สูงสุด 10 วัตถุ');return false;}
  if(!watchlist.includes(id))watchlist.push(id);
  saveWatch();return true;
}
function removeFromWatch(id){
  watchlist=watchlist.filter(x=>x!==id);saveWatch();
  if(curNorad===id)curNorad=watchlist[0]||id;
  refreshAll(false);
}
function selectObject(id){
  curNorad=id;localStorage.setItem('lastNorad',id);
  document.getElementById('noradInput').value=id;
  const s=summaries[id];
  if(isManuallyConfirmed(id))renderConfirmedObject(id);
  else if(s&&s.pred&&s.res)render(s.pred,s.res,lastWeather);else refreshAll(false);
  window.scrollTo({top:0,behavior:'smooth'});
}
document.addEventListener('DOMContentLoaded',()=>{
  const wl=document.createElement('section');
  wl.className='glass rounded-xl p-4';
  wl.innerHTML='<div class="flex flex-col md:flex-row md:items-center md:justify-between gap-3 mb-3"><div><h3 class="font-semibold text-lg">ฐานข้อมูลวัตถุที่ติดตาม</h3><p class="text-xs text-gray-400 mt-1">เลือกแถวเพื่อเปิดประวัติวงโคจร · เก็บข้อมูลในเบราว์เซอร์นี้</p></div><span id="wlCount" class="text-xs text-blue-300">0/10 รายการ</span></div><input id="watchlistSearch" type="search" placeholder="ค้นหาชื่อวัตถุหรือ NORAD ID..." class="w-full md:max-w-sm bg-slate-900 rounded-lg px-3 py-2 text-sm text-white mb-3"><div id="watchlist"></div>';
  document.getElementById('noradInput').closest('section').after(wl);
  const cp=document.createElement('div');cp.id='reentryConfirmationPanel';cp.className='mt-4';document.getElementById('orbitOverview').appendChild(cp);
  document.getElementById('watchlistSearch').addEventListener('input',renderWatchlist);
  if(!watchlist.includes(curNorad))watchlist.push(curNorad);
  saveWatch();
  document.getElementById('noradInput').value=curNorad;

  map=L.map('map').setView([10,100],3);
  const esri=L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',{attribution:'Tiles © Esri',maxZoom:18}).addTo(map);
  esri.on('tileerror',()=>{if(!tileFailed){tileFailed=true;map.removeLayer(esri);L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{attribution:'© OpenStreetMap',maxZoom:18}).addTo(map);}});
  orbitGroup=L.layerGroup().addTo(map);
  setTimeout(()=>map.invalidateSize(),300);
  // ล้าง Service Worker เก่า (ถ้ามี) แทนการลงทะเบียนใหม่ — กันหน้ารีโหลดวน
  if('serviceWorker' in navigator){try{navigator.serviceWorker.getRegistrations().then(rs=>rs.forEach(r=>r.unregister())).catch(()=>{});}catch(e){}}
  renderLearning();
  refreshAll(false);
  setInterval(()=>refreshAll(false),15*60000);
});
function predictFromInput(){
  const v=document.getElementById('noradInput').value.trim();
  if(addToWatch(v)){curNorad=String(parseInt(v,10));localStorage.setItem('lastNorad',curNorad);refreshAll(false);}
}
// อัตโนมัติ: ใช้แคช TLE ≤2 ชม. (ข้อมูลต้นทางอัปเดตราวทุก 2 ชม.) / กดปุ่ม 🔄: ข้ามแคชได้ถ้าเก่ากว่า 10 นาที
async function refreshAll(manual){
  if(refreshing){pendingRefresh=true;return;}
  refreshing=true;
  const st=document.getElementById('status');
  try{
    let ttl=2*HOUR;
    if(manual===true&&Date.now()-lastManual>10*60000){ttl=10*60000;lastManual=Date.now();}
    if(!watchlist.length){noPred();horizonNote('','hidden');renderWatchlist();st.textContent='ไม่มีรายการติดตาม';st.className='text-gray-400';return;}
    st.textContent='กำลังอัปเดต '+watchlist.length+' วัตถุ...';st.className='text-yellow-400';
    try{lastWeather=await fetchSpaceWeather();}catch(e){}
    let okCount=0;
    for(const id of watchlist){
      if(isManuallyConfirmed(id)){okCount++;continue;}
      try{
        const stateResponse=await fetch(API_BASE_URL+'/api/v1/reentry/'+encodeURIComponent(id)+'/status');
        if(stateResponse.ok){const state=await stateResponse.json();if(state.reentry_confirmed&&String(state.confirmation_source||'').startsWith('User-confirmed')){saveConfirmed(id,{confirmed_at_utc:state.decay_date,source:state.confirmation_source});okCount++;continue;}}
        const res=await fetchTLEHistory(id,30,ttl);
        const pred=predictReentry(res,lastWeather);
        summaries[id]={res:res,pred:pred};
        if(pred.status==='ok'&&pred.horizonDays>0&&pred.horizonDays<=45)LS.record(id,pred);
        okCount++;
      }catch(e){summaries[id]={error:e.message};}
      await new Promise(r=>setTimeout(r,300));
    }
    renderWatchlist();
    const s=summaries[curNorad];
    if(isManuallyConfirmed(curNorad))renderConfirmedObject(curNorad);
    else if(s&&s.pred&&s.res)render(s.pred,s.res,lastWeather);
    else{noPred();horizonNote('','hidden');toast('ดึงข้อมูลไม่ได้: '+((s&&s.error)||'ไม่ทราบสาเหตุ'));}
    renderLearning();
    st.textContent='อัปเดต '+okCount+'/'+watchlist.length+' วัตถุ '+new Date().toLocaleTimeString('th-TH',{hour:'2-digit',minute:'2-digit'});
    st.className='text-green-400';
  }finally{
    refreshing=false;
    if(pendingRefresh){pendingRefresh=false;refreshAll(false);}
  }
}

// ---------- RENDER ----------
const DT_OPT={day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'};
const fmtDT=(ms,tz)=>new Date(ms).toLocaleString('th-TH',Object.assign({timeZone:tz},DT_OPT));
const fmtD=(ms,tz)=>new Date(ms).toLocaleDateString('th-TH',{day:'numeric',month:'short',year:'numeric',timeZone:tz});
const fmtMY=(ms,tz)=>new Date(ms).toLocaleDateString('th-TH',{month:'short',year:'numeric',timeZone:tz});
function fmtUnc(ms){const h=ms/HOUR;if(h<48)return'± '+h.toFixed(1)+' ชม.';const d=h/24;if(d<90)return'± '+Math.round(d)+' วัน';return'± '+Math.round(d/30)+' เดือน';}
function setText(id,v){const el=document.getElementById(id);if(el)el.textContent=v;}
function horizonNote(text,color){let el=document.getElementById('horizonNote');if(!el){el=document.createElement('p');el.id='horizonNote';document.getElementById('confidenceBadge').closest('section').appendChild(el);}el.textContent=text;el.className='text-xs mt-3 '+color;}
function noPred(){['utcTime','utcUncertainty','ictTime','ictUncertainty','impactZone'].forEach(id=>setText(id,'-'));const b=document.getElementById('confidenceBadge');b.textContent='N/A';b.className='text-xs px-2 py-1 rounded-full bg-gray-600';}
function latBand(inc){return inc>90?180-inc:inc;}

function renderWatchlist(){
  const box=document.getElementById('watchlist'),cnt=document.getElementById('wlCount');
  if(!box)return;
  if(cnt)cnt.textContent=watchlist.length+'/10 รายการ';
  const query=(document.getElementById('watchlistSearch')?.value||'').trim().toLowerCase();
  const key=id=>{const s=summaries[id];return(s&&s.pred&&s.pred.status==='ok')?s.pred.horizonDays:1e9;};
  const ids=watchlist.slice().sort((a,b)=>key(a)-key(b));
  const rows=ids.map(id=>{
    const s=summaries[id],sel=(id===curNorad);
    const name=s&&s.res&&s.res.latest?(s.res.latest.name||('NORAD '+id)):'NORAD '+id;
    const p=s&&s.pred,history=s&&s.res?s.res.history:loadLocalHist(id);
    const latest=history.length?history[history.length-1]:null;
    const altitude=p&&Number.isFinite(p.currentAltitude)?p.currentAltitude:(latest&&latest.line2?estAlt(exMM(latest.line2)):null);
    const inc=p&&Number.isFinite(p.inclination)?p.inclination:(latest&&latest.line2?exInc(latest.line2):null);
    const rates=history.length?decaySeries(history).filter(x=>x.rate!==null&&Number.isFinite(x.rate)):[];
    const rate=rates.length?rates[rates.length-1].rate:null;
    let reentry='รอข้อมูล';
    if(s&&s.error)reentry='ดึงข้อมูลไม่สำเร็จ';
    else if(p){
      if(p.status==='ok')reentry=p.horizonDays>3650?'> 10 ปี':fmtD(p.time,'UTC');
      else if(p.status==='estimate')reentry='ประมาณการหยาบ';
      else if(p.status==='maneuver')reentry='พบการเร่งวงโคจร';
      else if(p.status==='stable')reentry='ไม่พบการสลายตัว';
      else reentry='ไม่รองรับโมเดล';
    }
    const epoch=latest?new Date(latest.epoch).toISOString().replace('T',' ').slice(0,16)+' UTC':'-';
    return {id,name,sel,altitude,inc,rate,epochs:history.length,reentry,epoch};
  }).filter(r=>(r.name+' '+r.id).toLowerCase().includes(query));
  if(!rows.length){
    box.innerHTML='<p class="text-sm text-gray-400 text-center py-8">'+(query?'ไม่พบรายการที่ตรงกับคำค้น':'ยังไม่มีวัตถุในฐานข้อมูล')+'</p>';
    return;
  }
  box.innerHTML='<table><thead><tr><th>NORAD ID</th><th>ชื่อวัตถุ</th><th>ความสูง (km)</th><th>Inclination</th><th>Decay rate (km/day)</th><th>Epochs</th><th>Epoch ล่าสุด (UTC)</th><th>ประมาณ Re-entry</th><th>จัดการ</th></tr></thead><tbody>'+
    rows.map(r=>'<tr class="'+(r.sel?'selected':'')+'" onclick="selectObject(\''+esc(r.id)+'\')">'+
      '<td class="font-mono text-blue-300">'+esc(r.id)+'</td><td class="font-medium">'+esc(r.name)+'</td>'+
      '<td>'+(r.altitude==null?'-':r.altitude.toFixed(2))+'</td><td>'+(r.inc==null?'-':r.inc.toFixed(3)+'°')+'</td>'+
      '<td>'+(r.rate==null?'-':r.rate.toFixed(4))+'</td><td>'+r.epochs+'</td><td class="font-mono">'+r.epoch+'</td>'+
      '<td>'+esc(r.reentry)+'</td><td><button class="db-remove" onclick="event.stopPropagation();removeFromWatch(\''+esc(r.id)+'\')">ลบ</button></td></tr>').join('')+
    '</tbody></table>';
}

function renderConfirmedObject(id){
  const c=confirmedObjects[String(id)]||{};noPred();setText('noradId',id);setText('dataSource','Manual confirmation');
  horizonNote('ยืนยันการเข้าชั้นบรรยากาศแล้ว · '+(c.confirmed_at_utc||'ไม่ระบุเวลา')+' · ระบบหยุดค้นหา OMM/TIP','text-green-300');
  const hist=loadLocalHist(id);renderOrbitRecords(hist);try{drawDecay(hist);}catch(e){}try{drawRate(hist);}catch(e){}renderConfirmationPanel(id);
}
function renderConfirmationPanel(id){
  const panel=document.getElementById('reentryConfirmationPanel');if(!panel)return;
  if(isManuallyConfirmed(id)){const c=confirmedObjects[id];panel.innerHTML='<div class="border border-green-500/40 rounded-lg p-3"><b class="text-green-300">✓ ยืนยัน Re-entry แล้ว</b><p class="text-xs mt-1">'+esc(c.confirmed_at_utc||'')+' UTC</p><button class="mt-2 w-full bg-blue-700 rounded-lg py-2" onclick="exportConfirmedOMM(\''+esc(id)+'\')">ดาวน์โหลด OMM + TIP (JSON)</button></div>';return;}
  panel.innerHTML='<div class="border border-yellow-500/30 rounded-lg p-3"><b class="text-yellow-200">ยืนยันการเข้าชั้นบรรยากาศ</b><p class="text-xs mt-1">เมื่อยืนยัน ระบบจะหยุดค้นหา OMM/TIP และคงประวัติ/กราฟไว้</p><label class="block text-xs mt-2">เวลา Re-entry (UTC)<input id="confirmedAtInput" type="datetime-local" class="w-full bg-gray-800 rounded-lg p-2 mt-1" value="'+new Date().toISOString().slice(0,16)+'"></label><button class="mt-2 w-full bg-amber-600 rounded-lg py-2" onclick="confirmReentry(\''+esc(id)+'\')">ยืนยัน Re-entry</button></div>';
}
async function confirmReentry(id){
  const v=document.getElementById('confirmedAtInput')?.value;if(!v){toast('กรุณาระบุเวลา UTC');return;}
  if(!confirm('ยืนยัน Re-entry ของ NORAD '+id+' และหยุดติดตาม?'))return;
  try{const d=new Date(v+'Z');const r=await fetch(API_BASE_URL+'/api/v1/reentry/'+id+'/confirm',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmed_at_utc:d.toISOString()})});if(!r.ok)throw Error((await r.text()).slice(0,200));const x=await r.json();saveConfirmed(id,{confirmed_at_utc:x.decay_date,source:x.confirmation_source});renderConfirmedObject(id);renderWatchlist();toast('ยืนยัน Re-entry แล้ว',true);}catch(e){toast('บันทึกไม่สำเร็จ: '+e.message);}
}
async function exportConfirmedOMM(id){
  try{let offset=0,records=[],more=true;while(more){const r=await fetch(API_BASE_URL+'/api/v1/omm/'+id+'/history?limit=500&offset='+offset);if(!r.ok)throw Error('OMM history HTTP '+r.status);const d=await r.json();records.push(...(d.items||[]));more=!!d.has_more;offset+=d.items?.length||0;if(!d.items?.length)break;}
  const r=await fetch(API_BASE_URL+'/api/v1/reentry/'+id+'/status');if(!r.ok)throw Error('TIP status HTTP '+r.status);const st=await r.json(),tip=st.latest_tip||null,actual=Date.parse(st.decay_date||''),tipTime=tip?Date.parse(tip.DECAY_EPOCH||''):NaN,delta=Number.isFinite(actual)&&Number.isFinite(tipTime)?Math.abs(actual-tipTime)/60000:null,tipMatch=tip&&delta!==null&&delta<=10?{record:tip,delta_minutes:delta}:null;
  const out={schema:'de-orbit-confirmed-reentry-v1',norad_id:id,object_name:st.object_name,reentry:{confirmed:true,confirmed_at_utc:st.decay_date,source:st.confirmation_source},omm_history:{count:records.length,records},latest_tip_within_10_minutes:tipMatch,tip_available:!!tip,tip_note:tipMatch?'TIP คลาดจากเวลายืนยันไม่เกิน 10 นาที':tip?'มี TIP แต่เวลาไม่ตรงเกณฑ์ 10 นาที':'ไม่พบ TIP'};
  const blob=new Blob([JSON.stringify(out,null,2)],{type:'application/json'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='de-orbit-'+id+'-archive.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  }catch(e){toast('ส่งออกไม่สำเร็จ: '+e.message);}
}
window.confirmReentry=confirmReentry;window.exportConfirmedOMM=exportConfirmedOMM;
function render(p,res,weather){
  const hd=p.horizonDays;
  let note='',nc='text-yellow-300',tU='-',tI='-',uU='-',uI='-',badge='N/A',bcls='bg-gray-600';
  if(p.status==='ok'){
    if(hd>3650){tU=tI='> 10 ปี';uU=uI='±หลายปี';note='🛰️ ยังอยู่สูง (~'+p.currentAltitude.toFixed(0)+' กม.) → อาจนานกว่า 10 ปี';}
    else{
      const f=hd>365?fmtMY:(hd>60?fmtD:fmtDT);
      tU=f(p.time,'UTC');tI=f(p.time,'Asia/Bangkok');uU=uI=fmtUnc(p.uncertainty);
      if(hd<0){note='⚠️ เวลาที่คำนวณได้ผ่านไปแล้ว — อาจตกไปแล้วหรือ TLE ล้าสมัย';nc='text-red-300';}
      else if(hd<3){note='🔥 คาดตกภายในไม่กี่วัน ติดตามอย่างใกล้ชิด';nc='text-red-300 font-bold';}
      else if(hd<7){note='🔥 คาดตกภายในสัปดาห์นี้';nc='text-red-300';}
      else if(hd<30){note='🔥 กำลังลดระดับเร็ว ติดตามอัปเดตรายวัน';nc='text-orange-300';}
      else if(hd>730){note='⏳ พยากรณ์ระยะไกลมาก (~'+(hd/365).toFixed(1)+' ปี) ขึ้นกับกิจกรรมดวงอาทิตย์ ±หลายปี';}
      else if(hd>365){note='📅 พยากรณ์ระยะไกล (>1 ปี) ±หลายเดือน';}
      else if(hd>30){note='🔭 พยากรณ์ระยะกลาง ±สัปดาห์-เดือน';nc='text-blue-300';}
      if(hd>=0&&hd<30&&p.tleAge>72)note+=' (TLE อายุ '+(p.tleAge/24).toFixed(1)+' วัน)';
      if(hd<=365&&hd>30&&p.currentAltitude>350)note+=' • ถ้าไม่มีการเร่งวงโคจร';
    }
    badge='คุณภาพ '+Math.round(p.quality)+'%';
    bcls=p.quality>=65?'bg-green-500':p.quality>=40?'bg-yellow-500':'bg-red-500';
  }else if(p.status==='estimate'){
    const hiDays=(p.rangeHi-Date.now())/DAY;
    const f=hiDays>3650?fmtMY:fmtD;
    const rng=p.days>3650?'> 10 ปี':fmtMY(Math.max(p.rangeLo,Date.now()),'UTC')+' – '+(hiDays>3650?'> 10 ปี':f(p.rangeHi,'UTC'));
    tU=tI=rng;uU=uI='ประมาณหยาบ';note='⚠️ '+p.note;nc='text-orange-300';badge='ประมาณ';bcls='bg-gray-600';
  }else{
    tU=tI='N/A';uU=uI='-';note=p.note||'';nc='text-red-300';
  }
  horizonNote(note,nc);
  setText('utcTime',tU);setText('ictTime',tI);setText('utcUncertainty',uU);setText('ictUncertainty',uI);
  const b=document.getElementById('confidenceBadge');b.textContent=badge;b.className='text-xs px-2 py-1 rounded-full '+bcls;
  const inc=p.inclination;const band=latBand(inc);
  setText('impactZone','แนวผ่านละติจูด ±'+band.toFixed(0)+'° (ระบุจุดตกไม่ได้)'+(band>=6?' • ครอบคลุมละติจูดไทย แต่ไม่ได้แปลว่าจะตกที่ไทย':''));
  setText('noradId',curNorad);
  setText('inclination',inc.toFixed(2)+'°');
  setText('currentAlt',p.currentAltitude.toFixed(1)+' กม.');
  setText('heroAltitude',p.currentAltitude.toFixed(2)+' km');
  setText('heroInclination',p.inclination.toFixed(3)+'°');
  setText('heroEpochs',String(res.history.length));
  const heroRates=decaySeries(res.history).filter(x=>x.rate!==null&&Number.isFinite(x.rate));
  setText('heroRate',heroRates.length?heroRates[heroRates.length-1].rate.toFixed(4)+' km/day':'รอข้อมูลเพิ่ม');
  setText('bstar',p.bstar?p.bstar.toExponential(2):'-');
  setText('kpIndex',p.kp!=null?p.kp.toFixed(1):'-');
  setText('tleAge',p.tleAge.toFixed(1)+' ชม.');
  setText('ensembleModels',p.models&&p.models.length?p.models.map(m=>m.name).join(', '):(p.method==='table'?'ตารางหยาบ':'-'));
  const real=res.history.length;
  const src=res.source==='offline'?'📴 ออฟไลน์: แคช + ประวัติในเครื่อง ':'🌐 Space-Track GP (ล่าสุด) + ประวัติสะสมในเครื่อง ';
  setText('dataSource',src+real+' ชุด'+(real<MIN_REAL_TLE?' (น้อยกว่า '+MIN_REAL_TLE+' → ใช้ค่าประมาณ)':''));
  renderLearning();
  setTimeout(()=>{
    try{drawDecay(res.history);}catch(e){console.error(e);}
    try{drawRate(res.history);}catch(e){console.error(e);}
    try{renderOrbitRecords(res.history,p);}catch(e){console.error(e);}
    try{drawProb(p);}catch(e){console.error(e);}
    try{drawMap(res,p);}catch(e){console.error(e);}
  },100);
}
function splitAntimeridian(pts){if(pts.length<2)return[];const segs=[];let cur=[pts[0]];for(let i=1;i<pts.length;i++){if(Math.abs(pts[i][1]-pts[i-1][1])>180){segs.push(cur);cur=[pts[i]];}else cur.push(pts[i]);}segs.push(cur);return segs.filter(s=>s.length>1);}
function drawMap(res,p){
  try{
    orbitGroup.clearLayers();
    const t=res.latest;
    const rec=satellite.twoline2satrec(t.line1,t.line2);
    const now=Date.now(),pts=[];let cur=null;
    // 30-second SGP4 sampling: denser computed positions, not cosmetic curve smoothing.
    const STEP_MS=30*1000,MAX_POINTS=2880;
    for(let i=0;i<MAX_POINTS;i++){
      const tm=new Date(now+i*STEP_MS);
      try{
        const pv=satellite.propagate(rec,tm);
        if(!pv.position)break;
        const gd=satellite.eciToGeodetic(pv.position,satellite.gstime(tm));
        if(gd.height<REENTRY_ALT)break;
        const la=satellite.degreesLat(gd.latitude),lo=satellite.degreesLong(gd.longitude);
        pts.push([la,lo]);
        if(i===0)cur={la:la,lo:lo};
      }catch(e){break;}
    }
    const band=latBand(p.inclination);
    [band,-band].forEach(b=>L.polyline([[b,-180],[b,180]],{color:'#ef4444',weight:1,opacity:.6,dashArray:'6 6'}).addTo(orbitGroup));
    splitAntimeridian(pts).forEach(s=>{L.polyline(s,{color:'#fbbf24',weight:2,opacity:.8}).addTo(orbitGroup);});
    if(cur){
      L.circleMarker([cur.la,cur.lo],{radius:8,fillColor:'#3b82f6',color:'#fff',weight:2,fillOpacity:.9}).addTo(orbitGroup);
      if(lastMapObj!==curNorad){map.setView([cur.la,cur.lo],3);lastMapObj=curNorad;}
    }
  }catch(e){console.error('drawMap error:',e);}
}
function labelsFor(hist){
  const span=hist.length>1?hist[hist.length-1].epoch-hist[0].epoch:0;
  return hist.map(h=>new Date(h.epoch).toLocaleString('th-TH',span<3*DAY?{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}:{day:'numeric',month:'short'}));
}
function drawDecay(hist){
  const ctx=document.getElementById('decayChart').getContext('2d');
  if(decayChart)decayChart.destroy();
  decayChart=new Chart(ctx,{type:'line',data:{labels:labelsFor(hist),datasets:[
    {label:'ความสูงเฉลี่ย (กม.) จาก TLE จริง',data:hist.map(h=>estAlt(exMM(h.line2))),borderColor:'#3b82f6',backgroundColor:'rgba(59,130,246,.1)',tension:.3,fill:true,pointRadius:hist.length<15?3:0},
    {label:'ระดับตก ~'+REENTRY_ALT+' กม.',data:hist.map(()=>REENTRY_ALT),borderColor:'#ef4444',borderDash:[6,6],pointRadius:0,fill:false}
  ]},options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:'#fff'}}},scales:{y:{ticks:{color:'#9ca3af'},grid:{color:'rgba(255,255,255,.1)'}},x:{ticks:{color:'#9ca3af',maxRotation:45},grid:{color:'rgba(255,255,255,.1)'}}}}});
}

function decaySeries(hist){
  const rows=hist.filter(h=>h&&h.line1&&h.line2&&Number.isFinite(Number(h.epoch))).slice().sort((a,b)=>a.epoch-b.epoch);
  return rows.map((h,i)=>{
    const altitude=estAlt(exMM(h.line2)),prev=i?rows[i-1]:null;
    const prevAlt=prev?estAlt(exMM(prev.line2)):null;
    const days=prev?(h.epoch-prev.epoch)/DAY:0;
    return {record:h,altitude,rate:prev&&days>0?(prevAlt-altitude)/days:null};
  });
}
function drawRate(hist){
  const canvas=document.getElementById('rateChart');if(!canvas)return;
  const rows=decaySeries(hist),usable=rows.filter(x=>x.rate!==null&&Number.isFinite(x.rate));
  if(rateChart)rateChart.destroy();
  rateChart=new Chart(canvas.getContext('2d'),{type:'line',data:{
    labels:usable.map(x=>new Date(x.record.epoch).toLocaleString('th-TH',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})),
    datasets:[{label:'การสูญเสียระดับความสูง (km/day)',data:usable.map(x=>x.rate),borderColor:'#fb923c',backgroundColor:'rgba(251,146,60,.12)',tension:.2,fill:true,pointRadius:usable.length<20?3:0}]
  },options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:'#fff'}},tooltip:{callbacks:{label:c=>c.parsed.y.toFixed(4)+' km/day'}}},
    scales:{y:{title:{display:true,text:'km/day (+ ลดระดับ, − สูงขึ้น)',color:'#9ca3af'},ticks:{color:'#9ca3af'},grid:{color:'rgba(255,255,255,.1)'}},
    x:{ticks:{color:'#9ca3af',maxRotation:45},grid:{color:'rgba(255,255,255,.1)'}}}}});
}
function renderOrbitRecords(hist){
  const rows=decaySeries(hist),body=document.getElementById('orbitRecordsBody');if(!body)return;
  const usable=rows.filter(x=>x.rate!==null&&Number.isFinite(x.rate));
  setText('recordCount',String(rows.length));
  if(rows.length>1)setText('recordSpan',((rows[rows.length-1].record.epoch-rows[0].record.epoch)/DAY).toFixed(1)+' วัน');
  else setText('recordSpan','ข้อมูลยังไม่พอ');
  if(usable.length){
    const avg=usable.reduce((s,x)=>s+x.rate,0)/usable.length;
    setText('meanDecayRate',avg.toFixed(4)+' km/day');
    setText('latestDecayRate',usable[usable.length-1].rate.toFixed(4)+' km/day');
  }else{setText('meanDecayRate','-');setText('latestDecayRate','-');}
  if(!rows.length){body.innerHTML='<tr><td colspan="6" class="py-4 text-center text-gray-400">ยังไม่มีข้อมูล</td></tr>';return;}
  body.innerHTML=rows.slice().reverse().map(x=>{
    const h=x.record;
    return '<tr class="border-b border-white/10"><td class="py-2 pr-3 whitespace-nowrap">'+new Date(h.epoch).toISOString().replace('T',' ').slice(0,19)+' UTC</td>'+
      '<td class="py-2 pr-3">'+x.altitude.toFixed(2)+'</td><td class="py-2 pr-3">'+(x.rate===null?'-':x.rate.toFixed(4))+'</td>'+
      '<td class="py-2 pr-3">'+exInc(h.line2).toFixed(3)+'°</td><td class="py-2 pr-3">'+exEcc(h.line2).toFixed(6)+'</td>'+
      '<td class="py-2">'+exBStar(h.line1).toExponential(3)+'</td></tr>';
  }).join('');
}
function exportOrbitData(format){
  const ids=Array.from(new Set(watchlist.concat([String(curNorad)])));
  const payload={schema:'de-orbit-orbital-history-v1',exported_at:new Date().toISOString(),objects:[]};
  ids.forEach(id=>{
    const records=loadLocalHist(id);
    payload.objects.push({norad_id:id,records:records.map(h=>({
      name:h.name||'',epoch_utc:new Date(h.epoch).toISOString(),line1:h.line1||null,line2:h.line2||null,
      altitude_km:h.line1&&h.line2?Number(estAlt(exMM(h.line2)).toFixed(5)):null,
      inclination_deg:h.line2?exInc(h.line2):null,eccentricity:h.line2?exEcc(h.line2):null,
      bstar:h.line1?exBStar(h.line1):null,source:h.source||'TLE history'
    }))});
  });
  const rows=payload.objects.flatMap(o=>o.records.map(r=>Object.assign({norad_id:o.norad_id},r)));
  let content,mime,ext;
  if(format==='csv'){
    const cols=['norad_id','name','epoch_utc','altitude_km','inclination_deg','eccentricity','bstar','source','line1','line2'];
    const quote=v=>'"'+String(v===undefined||v===null?'':v).replace(/"/g,'""')+'"';
    content=[cols.join(','),...rows.map(r=>cols.map(k=>quote(r[k])).join(','))].join('\n');
    mime='text/csv;charset=utf-8';ext='csv';
  }else{content=JSON.stringify(payload,null,2);mime='application/json';ext='json';}
  const blob=new Blob([content],{type:mime}),url=URL.createObjectURL(blob),link=document.createElement('a');
  link.href=url;link.download='de-orbit-'+curNorad+'-history.'+ext;link.click();URL.revokeObjectURL(url);
}
window.exportOrbitData=exportOrbitData;

function drawProb(p){
  const ctx=document.getElementById('probabilityChart').getContext('2d');
  if(probChart){probChart.destroy();probChart=null;}
  if(p.status!=='ok'||p.horizonDays>365)return;
  const uncH=p.uncertainty/HOUR;
  const half=Math.max(12,Math.ceil(uncH*1.5));
  const step=Math.max(1,Math.round(half/12));
  const longSpan=half*2>48;
  const lb=[],dt=[];
  for(let i=-half;i<=half;i+=step){
    const d=new Date(p.time+i*HOUR);
    lb.push(longSpan?d.toLocaleString('th-TH',{day:'numeric',month:'short',hour:'2-digit',timeZone:'UTC'}):d.getUTCHours()+':00');
    dt.push(Math.exp(-0.5*Math.pow((i*HOUR)/p.uncertainty,2))*100);
  }
  const g=ctx.createLinearGradient(0,0,0,180);g.addColorStop(0,'rgba(59,130,246,.8)');g.addColorStop(1,'rgba(59,130,246,.1)');
  probChart=new Chart(ctx,{type:'line',data:{labels:lb,datasets:[{label:'ความเป็นไปได้สัมพัทธ์ (UTC, ไม่ใช่ความน่าจะเป็นที่สอบเทียบแล้ว)',data:dt,borderColor:'#3b82f6',backgroundColor:g,tension:.4,fill:true,pointRadius:0}]},options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{labels:{color:'#fff'}}},scales:{y:{beginAtZero:true,max:100,ticks:{color:'#9ca3af',callback:v=>v+'%'},grid:{color:'rgba(255,255,255,.1)'}},x:{ticks:{color:'#9ca3af',maxRotation:45},grid:{color:'rgba(255,255,255,.1)'}}}}});
}

// ---------- LEARNING UI ----------
function renderLearning(){
  const s=LS.stats();
  const bar=document.getElementById('learningProgress');if(bar)bar.style.width=s.progress+'%';
  setText('learningPercent',s.objects+'/10');
  const lines=['บันทึกผลจริงแล้ว '+s.objects+' วัตถุ ('+s.matched+' การพยากรณ์) | รอผล '+s.pending+' วัตถุ'];
  if(s.matched)lines.push('อยู่ในช่วง ± ที่ประกาศ: '+s.inside.toFixed(0)+'%');
  s.buckets.forEach(b=>{if(b.n)lines.push('ล่วงหน้า '+b.label+': คลาดเฉลี่ย '+b.mae.toFixed(1)+' ชม. (n='+b.n+')');});
  const li=document.getElementById('learningInfo');if(li){li.textContent=lines.join('\n');li.style.whiteSpace='pre-line';}
  setText('learningStatus',s.matched?'📈 มีสถิติ':'⏳ รอบันทึกผลจริง');
  drawHistory();
}
function drawHistory(){
  const h=LS.history(),c=document.getElementById('learningHistory');
  const sel=document.getElementById('actualId');
  if(sel){
    const ids=LS.pendingIds();
    sel.innerHTML=ids.length?ids.map(i=>'<option value="'+esc(i)+'">NORAD '+esc(i)+'</option>').join(''):'<option value="">ยังไม่มีรายการรอผล</option>';
  }
  if(!c)return;
  if(!h.length){c.innerHTML='<p class="text-gray-400 text-center py-8">ยังไม่มีข้อมูล</p>';return;}
  let html='';
  h.forEach(x=>{
    const q=x.quality!=null?x.quality:x.confidence;
    html+='<div class="glass rounded-lg p-3">';
    html+='<div class="flex justify-between mb-1"><span class="font-semibold">NORAD '+esc(x.noradId)+'</span><span class="text-xs '+(x.status==='matched'?'text-green-400':'text-yellow-400')+'">'+(x.status==='matched'?'บันทึกผลจริงแล้ว':'รอผล')+'</span></div>';
    html+='<div class="text-xs text-gray-400"><div>ทำนาย: '+new Date(x.predictedTime).toLocaleString('th-TH')+'</div>';
    if(x.error!=null)html+='<div class="text-green-400">คลาดเคลื่อน: '+(x.error/HOUR).toFixed(1)+' ชม. (จริง − ทำนาย)</div>';
    if(q!=null)html+='<div>คุณภาพ: '+Number(q).toFixed(0)+'%</div>';
    html+='</div></div>';
  });
  c.innerHTML=html;
}
function submitActual(){
  const id=document.getElementById('actualId').value,v=document.getElementById('actualTime').value;
  if(!id){toast('ยังไม่มีรายการรอผลให้บันทึก');return;}
  const t=new Date(v).getTime();
  if(!v||!isFinite(t)){toast('กรอกวันเวลาที่ตกจริง');return;}
  const n=LS.recordActual(id,t);
  document.getElementById('actualTime').value='';
  renderLearning();
  toast(n?'บันทึกแล้ว '+n+' การพยากรณ์ของ NORAD '+id:'ไม่พบรายการรอผลของ NORAD '+id,true);
}
window.recordActualReentry=function(id,dateStr){const n=LS.recordActual(id,new Date(dateStr).getTime());renderLearning();return n;};

function renderSimulationMap(track, impact){
  if(!simMap){
    simMap=L.map('simulationMap').setView([0,0],2);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{attribution:'© OpenStreetMap',maxZoom:18}).addTo(simMap);
    simLayer=L.layerGroup().addTo(simMap);
  }
  simLayer.clearLayers();
  const segments=[];let current=[];
  for(const p of track){
    const point=[Number(p.latitude_deg),Number(p.longitude_deg)];
    if(!Number.isFinite(point[0])||!Number.isFinite(point[1]))continue;
    if(current.length&&Math.abs(point[1]-current[current.length-1][1])>180){if(current.length>1)segments.push(current);current=[point];}
    else current.push(point);
  }
  if(current.length>1)segments.push(current);
  const lines=[];
  for(const seg of segments)lines.push(L.polyline(seg,{color:'#f97316',weight:3,opacity:.9}).addTo(simLayer));
  if(impact&&track.length){
    const last=track[track.length-1];
    L.circleMarker([last.latitude_deg,last.longitude_deg],{radius:8,color:'#fff',weight:2,fillColor:'#ef4444',fillOpacity:1})
      .bindPopup('Modelled ground intersection').addTo(simLayer);
  }
  if(lines.length){
    const group=L.featureGroup(lines);
    simMap.fitBounds(group.getBounds().pad(0.12));
  }else if(track.length){
    const p=track[track.length-1];simMap.setView([p.latitude_deg,p.longitude_deg],4);
  }
  setTimeout(()=>simMap.invalidateSize(),120);
}


// ---------- CLOUD TLE ACQUISITION ----------
let cloudTle = null;
function setCloudTleInfo(message, color='text-gray-300'){
  const el=document.getElementById('cloudTleInfo');
  if(el){el.textContent=message;el.className='text-xs whitespace-pre-line '+color;}
}
function tleAgeLabel(epoch){
  const hours=(Date.now()-new Date(epoch).getTime())/HOUR;
  if(!Number.isFinite(hours))return 'อ่าน Epoch ไม่ได้';
  const age=hours<0?'Epoch อยู่ในอนาคต':hours<24?hours.toFixed(1)+' ชั่วโมง':(hours/24).toFixed(1)+' วัน';
  return age;
}
async function fetchCloudTLE(){
  const btn=document.getElementById('fetchCloudTleBtn');
  const status=document.getElementById('simRunStatus');
  const base=API_BASE_URL;
  const id=String(document.getElementById('cloudNoradInput').value||document.getElementById('noradInput').value||curNorad||'').trim();
  try{

    if(!/^\d{1,6}$/.test(id)||Number(id)<1||Number(id)>999999)throw new Error('Catalog ID ต้องเป็นตัวเลข 1–999999');

    btn.disabled=true;btn.classList.add('opacity-50');
    setCloudTleInfo('กำลังดึง GP OMM จาก Space-Track… หาก Render เพิ่งพักบริการ อาจใช้เวลาเริ่มระบบ 30–60 วินาที','text-yellow-300');
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),90000);
    let response;
    try{response=await fetch(base+'/api/v1/omm/'+encodeURIComponent(id),{method:'GET',headers:{'Accept':'application/json'},signal:controller.signal});}
    finally{clearTimeout(timer);}
    let data=await response.json().catch(()=>({}));
    if(!response.ok){
      const detail=data.detail;
      const sourceErrors=detail&&typeof detail==='object'&&Array.isArray(detail.sources_checked)
        ? detail.sources_checked.map(x=>x.source+': '+(x.error||x.status)).join(' | '):'';
      throw new Error((detail&&typeof detail==='object'?detail.message:detail)||('Backend ตอบ HTTP '+response.status)+(sourceErrors?' · '+sourceErrors:''));
    }
    if(Number(data.catalog_id)!==Number(id)||!data.omm_fields||!Number.isFinite(new Date(data.epoch_utc).getTime()))throw new Error('OMM ไม่ผ่านการตรวจสอบ Catalog ID หรือ Epoch');
    const epochMs=new Date(data.epoch_utc).getTime(),ex=data.tle_export||null;
    if(ex&&!validTLE(ex.line1,ex.line2,id))throw new Error('TLE export จาก OMM ไม่ผ่าน checksum');
    cloudTle={norad_id:Number(id),name:data.name||('CATALOG '+id),line1:ex?ex.line1:null,line2:ex?ex.line2:null,
      omm_fields:data.omm_fields,format:'OMM',epoch:epochMs,epoch_utc:data.epoch_utc,source:data.source||'ไม่ระบุ',
      source_url:data.source_url||'',fetched_at_utc:data.fetched_at_utc||new Date().toISOString()};
    collectCatalogRecord(id,cloudTle);saveCache(id,cloudTle);
    document.getElementById('cloudNoradInput').value=id;
    const ageHours=(Date.now()-epochMs)/HOUR;
    const freshness=ageHours>72?'ข้อมูลเก่ากว่า 72 ชั่วโมง — ควรตรวจสอบก่อนจำลอง':ageHours>24?'ข้อมูลเก่ากว่า 24 ชั่วโมง':'ข้อมูลค่อนข้างใหม่';
    const color=ageHours>72?'text-red-300':ageHours>24?'text-yellow-300':'text-green-300';
    const sourceLines=(data.sources_checked||[]).map(x=>{
      const mark=x.status==='ok'?'✓':'✕';
      const epoch=x.epoch_utc?' · Epoch '+new Date(x.epoch_utc).toLocaleString('th-TH',{timeZone:'UTC'})+' UTC':'';
      return mark+' '+x.source+epoch+(x.error?' · '+x.error:'');
    });
    const candidateLines=(data.candidates||[]).map((x,i)=>(i+1)+'. '+x.source+' · Epoch '+new Date(x.epoch_utc).toLocaleString('th-TH',{timeZone:'UTC'})+' UTC'+(x.source===data.selected_source?' ← เลือกใช้':''));
    const detailText='✓ '+cloudTle.name+' (#'+id+') · OMM · '+(ex?'มี TLE export สำหรับระบบเดิม':'Catalog ID 6 หลัก ใช้ OMM โดยตรง')+
      ' · Epoch '+new Date(epochMs).toLocaleString('th-TH',{timeZone:'UTC'})+' UTC · อายุ '+tleAgeLabel(data.epoch_utc)+
      ' · ดึงเมื่อ '+new Date(cloudTle.fetched_at_utc).toLocaleString('th-TH')+' · '+freshness+
      '\n\nผลตรวจแหล่งข้อมูล:\n'+sourceLines.join('\n')+'\n\nชุด OMM ที่ผ่านการตรวจสอบ:\n'+candidateLines.join('\n')+
      '\n\nหมายเหตุ: '+(data.source_independence_note||'แหล่งข้อมูลอาจมีต้นทางร่วมกัน');
    setCloudTleInfo(detailText,color);
    if(status){status.textContent='รับ OMM แล้ว — บันทึกเข้าประวัติ TLE กลางในเครื่อง และพร้อมจำลองบน Cloud';status.className='text-xs text-green-300';}
  }catch(err){
    cloudTle=null;
    const msg=err.name==='AbortError'?'หมดเวลารอ Backend (90 วินาที) — ตรวจสอบ Render ว่าบริการทำงานอยู่':err.message;
    setCloudTleInfo('ดึง OMM ไม่สำเร็จ: '+msg,'text-red-300');
    if(status){status.textContent='ดึง OMM ไม่สำเร็จ: '+msg;status.className='text-xs text-red-300';}
  }finally{btn.disabled=false;btn.classList.remove('opacity-50');}
}
window.fetchCloudTLE=fetchCloudTLE;

async function runCloudSimulation(){
  const btn=document.getElementById('runSimulationBtn');
  const status=document.getElementById('simRunStatus');
  btn.disabled=true;btn.classList.add('opacity-50');
  try{
    const base=API_BASE_URL;

    if(!cloudTle)throw new Error('กรุณากรอก Catalog ID แล้วกด “ดึง OMM/TLE” ก่อนเริ่มจำลอง');
    const number=id=>Number(document.getElementById(id).value);
    const payload={
      tle_line1:cloudTle.line1||null,
      tle_line2:cloudTle.line2||null,
      omm_fields:cloudTle.omm_fields||null,
      start_time_utc:new Date().toISOString(),
      max_search_hours:168,
      max_simulation_seconds:1800,
      sample_interval_s:2,
      mass_kg:number('simMass'),
      reference_area_m2:number('simArea'),
      drag_coefficient:number('simCd'),
      nose_radius_m:number('simNose'),
      f107_sfu:number('simF107'),
      f107a_sfu:number('simF107a'),
      ap:number('simAp')
    };
    for(const k of ['mass_kg','reference_area_m2','drag_coefficient','nose_radius_m','f107_sfu','f107a_sfu','ap']){
      if(!Number.isFinite(payload[k]))throw new Error('กรุณาตรวจสอบค่าพารามิเตอร์การจำลอง');
    }
    status.textContent='กำลังส่ง OMM/TLE ของ '+cloudTle.name+' (#'+cloudTle.norad_id+') ไปยัง Cloud และคำนวณ…';
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),180000);
    let response;
    try{response=await fetch(base+'/api/v1/simulate',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),signal:controller.signal
    });}finally{clearTimeout(timer);}
    const data=await response.json().catch(()=>({}));
    if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
    const track=data.track||[];
    const last=track.length?track[track.length-1]:null;
    document.getElementById('simStatus').textContent=data.status||'-';
    document.getElementById('simElapsed').textContent=(Number(data.elapsed_simulation_s||0)/60).toFixed(1)+' นาที';
    document.getElementById('simPeakQ').textContent=(Number(data.peak_dynamic_pressure_Pa||0)/1000).toFixed(2)+' kPa';
    document.getElementById('simPeakHeat').textContent=(Number(data.peak_convective_heat_flux_W_m2||0)/1e6).toFixed(3)+' MW/m²';
    document.getElementById('simPeakDecel').textContent=(Number(data.peak_drag_deceleration_m_s2||0)/9.80665).toFixed(2)+' g';
    document.getElementById('simImpact').textContent=data.impact&&last
      ?Number(last.latitude_deg).toFixed(3)+'°, '+Number(last.longitude_deg).toFixed(3)+'°'
      :'ยังไม่ถึงพื้นในช่วงจำลอง';
    document.getElementById('simModelNote').textContent=
      'เริ่มที่ '+Number(data.entry_interface.altitude_km).toFixed(1)+' km · '+data.model.atmosphere+
      ' · '+track.length+' จุดแสดงผล · '+data.model.integration;
    renderSimulationMap(track,!!data.impact);
    status.textContent='จำลองเสร็จแล้ว — '+cloudTle.name+' (#'+cloudTle.norad_id+') · ตรวจสอบข้อจำกัดและสมมติฐานก่อนตีความผล';
    status.className='text-xs text-green-300';
  }catch(err){
    status.textContent='ไม่สำเร็จ: '+(err.name==='AbortError'?'หมดเวลารอผลจำลอง (180 วินาที)':err.message);
    status.className='text-xs text-red-300';
  }finally{
    btn.disabled=false;btn.classList.remove('opacity-50');
  }
}
window.runCloudSimulation=runCloudSimulation;

function showTab(name,btn){
  document.querySelectorAll('.tab-content').forEach(el=>el.classList.add('hidden'));
  document.querySelectorAll('.tab-btn').forEach(el=>el.classList.remove('tab-active'));
  document.getElementById('tab-'+name).classList.remove('hidden');
  btn.classList.add('tab-active');
  if(name==='map')setTimeout(()=>map.invalidateSize(),100);
  if(name==='simulation'&&simMap)setTimeout(()=>simMap.invalidateSize(),150);
  if(name==='decay'){if(decayChart)decayChart.resize();if(rateChart)rateChart.resize();if(probChart)probChart.resize();}
}
function clearLearningData(){if(confirm('ล้างสถิติและบันทึกผลทั้งหมด?')){LS.clear();renderLearning();}}
function toast(msg,ok){const n=document.createElement('div');n.className='fixed top-24 left-1/2 transform -translate-x-1/2 '+(ok?'bg-green-600/90':'bg-red-500/90')+' px-4 py-2 rounded-lg shadow-xl z-50 text-sm max-w-xs text-center';n.textContent=(ok?'✅ ':'⚠️ ')+msg;document.body.appendChild(n);setTimeout(()=>n.remove(),5000);}
window.selectObject=selectObject;
window.removeFromWatch=removeFromWatch;

// ===== DE-ORBIT OMM DATABASE MODE =====
const OMM_PAGE_SIZE=100;
const OMM_CHART_PAGE_SIZE=500;
let ommObjects=[],selectedOmmId='',ommBusy=false,ommHistoryCache={},ommChartCache={},ommCharts={},ommReentryCache={},ommSearchQuery='';
function ommEscape(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
function ommValue(f,...keys){for(const k of keys){const u=k.toUpperCase(),l=k.toLowerCase();if(f&&f[k]!=null&&f[k]!=='')return f[k];if(f&&f[u]!=null&&f[u]!=='')return f[u];if(f&&f[l]!=null&&f[l]!=='')return f[l];}return null;}
function ommNum(f,...keys){const v=ommValue(f,...keys);if(v===null)return null;const n=Number(v);return Number.isFinite(n)?n:null;}
function ommFmt(v,d=6){return v==null?'-':typeof v==='number'?v.toFixed(d):String(v);}
function ommApiBase(){return API_BASE_URL;}
async function ommApi(path,options={}){
 const base=ommApiBase();

 let response;
 try{
  response=await fetch(base+path,{...options,headers:{Accept:'application/json',...(options.headers||{})}});
 }catch(error){
  throw new Error('Browser ติดต่อ Backend ไม่สำเร็จ (อาจเป็น CORS, DNS, TLS หรือเครือข่าย) · ตรวจสอบสถานะบริการ Backend และการตั้งค่า Space-Track credentials ใน Render');
 }
 const data=await response.json().catch(()=>({}));
 if(!response.ok){const d=data.detail;throw new Error((d&&typeof d==='object'?d.message: d)||('Backend HTTP '+response.status));}
 return data;
}
function ommInitDatabase(){
 const main=document.querySelector('main');if(!main)return;
 main.innerHTML=[
 '<section class="omm-panel"><div class="omm-heading"><div><h2>OMM CATALOG DATABASE</h2><p>ฐานข้อมูลวัตถุวงโคจรและประวัติชุดข้อมูล OMM บน Cloud</p></div><span id="ommDbStatus">กำลังเชื่อมต่อ…</span></div>',
 '<div class="omm-controls"><label>NORAD Catalog ID<input id="ommNewId" type="number" min="1" max="999999" step="1" placeholder="เช่น 101526"></label><button onclick="addOmmObject()">เพิ่มวัตถุ</button><button onclick="refreshAll(true)">อัปเดตทั้งหมด</button></div>',
 '<p class="omm-note">Backend ดึง GP OMM จาก Space-Track แหล่งเดียว · Update All ใช้คำขอแบบกลุ่ม ลดการรอทีละวัตถุ · บันทึก Snapshot เฉพาะ Epoch ใหม่</p>', '<div id="ommUpdateProgress" class="omm-note" style="display:none;margin-top:10px"><div style="display:flex;justify-content:space-between;gap:10px"><strong id="ommUpdatePhase">เตรียมอัปเดต…</strong><span id="ommUpdateCount">0/0</span></div><div style="height:8px;background:#26364d;border-radius:99px;overflow:hidden;margin-top:8px"><div id="ommUpdateBar" style="height:8px;width:0%;background:#34d399;transition:width .2s"></div></div><div id="ommUpdateDetail" style="margin-top:6px">กำลังเริ่มงานเบื้องหลัง</div></div></section>',
 '<section class="omm-panel"><div class="omm-heading"><div><h3>CATALOG WATCHLIST</h3><p>รายการวัตถุที่บันทึกในฐานข้อมูลกลาง</p></div><span id="ommObjectCount">0 objects</span></div><div class="omm-controls"><label>ค้นหาเลข NORAD<input id="ommSearchNorad" type="search" inputmode="numeric" placeholder="พิมพ์เลข NORAD เพื่อค้นหา" oninput="filterOmmCatalog(this.value)"></label></div><div class="omm-table-wrap"><table class="omm-table"><thead><tr><th>NORAD ID</th><th>Object</th><th>สถานะ</th><th>Snapshots</th><th>Latest Epoch (UTC)</th><th>Last captured (UTC)</th><th>Source</th><th></th></tr></thead><tbody id="ommObjectRows"></tbody></table></div></section>',
 '<section class="omm-panel"><div class="omm-heading"><div><h3 id="ommSelectedTitle">OBJECT HISTORY</h3><p id="ommSelectedSub">เลือกวัตถุจากตารางด้านบนเพื่อดูประวัติ</p></div><div class="omm-actions"><button onclick="refreshOmmObject(selectedOmmId,true)">ดึง OMM ล่าสุด</button><button onclick="exportOmmHistory(selectedOmmId)">ส่งออก JSON วัตถุที่เลือก</button></div></div>',
 '<div class="omm-stats"><div><small>Snapshots</small><strong id="ommStatCount">-</strong></div><div><small>Latest Mean Motion</small><strong id="ommStatMotion">-</strong></div><div><small>Latest Inclination</small><strong id="ommStatInc">-</strong></div><div><small>Latest Eccentricity</small><strong id="ommStatEcc">-</strong></div></div>',
 '<section class="omm-panel" style="margin:0 0 14px;padding:14px"><div class="omm-heading"><div><h3>RE-ENTRY CONFIRMATION</h3><p>ยืนยันสถานะจาก Space-Track SATCAT และเก็บ TIP ฉบับล่าสุดเพียงรายการเดียวเมื่อพบวัน Decay</p></div><button id="ommReentryCheckBtn" onclick="checkOmmReentry()">ตรวจสอบ Re-entry</button></div><div id="ommReentryResult" class="omm-note">ยังไม่ได้ตรวจสอบสถานะ Re-entry ของวัตถุนี้</div></section>',
 '<section class="omm-panel" style="margin:0 0 14px;padding:14px"><div class="omm-heading"><div><h3>📈 กราฟองค์ประกอบวงโคจร</h3><p>แสดงการเปลี่ยนแปลงตาม Epoch จากประวัติ OMM ทุก Snapshot ของวัตถุที่เลือก</p></div><span id="ommChartStatus" class="omm-note">กำลังรอข้อมูล</span></div><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px"><div style="height:230px"><canvas id="ommAltitudeChart"></canvas></div><div style="height:230px"><canvas id="ommInclinationChart"></canvas></div><div style="height:230px"><canvas id="ommEccentricityChart"></canvas></div><div style="height:230px"><canvas id="ommMeanMotionChart"></canvas></div><div style="height:230px"><canvas id="ommRaanChart"></canvas></div><div style="height:230px"><canvas id="ommBstarChart"></canvas></div></div><p class="omm-note">Perigee/Apogee คำนวณโดยประมาณจาก Mean Motion และ Eccentricity ไม่ใช่ค่าความสูงจากการวัดโดยตรง · กราฟอื่นแสดงค่าจาก OMM ตาม Epoch</p></section>',
 '<div class="omm-table-wrap"><table class="omm-table"><thead><tr><th>Captured UTC</th><th>Epoch UTC</th><th>Mean Motion</th><th>Eccentricity</th><th>Inclination</th><th>RAAN</th><th>Arg. Pericenter</th><th>Mean Anomaly</th><th>B*</th><th>Source</th><th></th></tr></thead><tbody id="ommHistoryRows"></tbody></table></div>',
 '<div class="omm-actions" style="margin-top:12px"><button id="ommOlderBtn" onclick="loadOlderOmmHistory()">โหลดประวัติเก่ากว่า</button><span id="ommPageInfo" class="omm-note"></span></div>',
 '<details class="omm-raw"><summary>ดูข้อมูล OMM ดิบของ Snapshot ที่เลือก</summary><pre id="ommRawJson">ยังไม่ได้เลือก Snapshot</pre></details></section>',
 '<p class="omm-footnote">ไม่คำนวณหรือคาดการณ์ Re-entry · ประวัติ OMM จัดเก็บบน Supabase ของ DE-ORBIT แยกจาก Rocket Planner และอ่านย้อนหลังได้แบบแบ่งหน้า ไม่มีการตัดประวัติที่ 200 รายการ</p>'
 ].join('');

 setText('status','OMM database');
 loadOmmCatalog();
}
async function loadOmmCatalog(){
 const status=document.getElementById('ommDbStatus');
 try{
  if(status)status.textContent='กำลังโหลด Catalog จาก Cloud…';
  const data=await ommApi('/api/v1/omm-catalog');
  ommObjects=(data.items||[]).map(x=>String(x.norad_id)).sort((a,b)=>Number(a)-Number(b));
  if(!selectedOmmId||!ommObjects.includes(selectedOmmId))selectedOmmId=ommObjects[0]||'';
  const summaries=await Promise.all(ommObjects.map(async id=>{
   try{
    const [h,state]=await Promise.all([
     ommApi('/api/v1/omm/'+id+'/history?limit=1&offset=0'),
     ommApi('/api/v1/reentry/'+id+'/status')
    ]);
    return{id,total:h.total||0,latest:h.items?.[0]||null,reentry:state};
   }catch(e){
    try{const h=await ommApi('/api/v1/omm/'+id+'/history?limit=1&offset=0');return{id,total:h.total||0,latest:h.items?.[0]||null,reentry:null};}
    catch(_){return{id,total:0,latest:null,reentry:null};}
   }
  }));
  ommHistoryCache={};
  summaries.forEach(x=>{
   ommHistoryCache[x.id]={items:x.latest?[x.latest]:[],total:x.total,offset:x.latest?1:0,has_more:x.total>1};
   if(x.reentry)ommReentryCache[x.id]=x.reentry;
  });
  renderOmmDatabase();
  if(selectedOmmId)await loadOmmHistory(selectedOmmId,false);
  if(status)status.textContent='เชื่อมต่อฐานข้อมูลแล้ว · '+ommObjects.length+' วัตถุ';
 }catch(e){if(status)status.textContent=e.message;renderOmmDatabase();}
}
function filterOmmCatalog(value){
 ommSearchQuery=String(value||'').trim().toLowerCase();
 renderOmmDatabase();
}
function renderOmmDatabase(){
 const body=document.getElementById('ommObjectRows');if(!body)return;
 setText('ommObjectCount',ommObjects.length+' objects');
 if(!ommObjects.length){body.innerHTML='<tr><td colspan="8" class="omm-empty">ยังไม่มีวัตถุในฐานข้อมูล เพิ่ม NORAD ID เพื่อเริ่มเก็บข้อมูล</td></tr>';renderOmmHistory();return;}
 const visible=ommObjects.filter(id=>{
  const cache=ommHistoryCache[id]||{},name=String(cache.items?.[0]?.object_name||'').toLowerCase();
  return !ommSearchQuery||id.includes(ommSearchQuery)||name.includes(ommSearchQuery);
 });
 if(!visible.length){body.innerHTML='<tr><td colspan="8" class="omm-empty">ไม่พบ NORAD ID ที่ตรงกับคำค้นหา</td></tr>';renderOmmHistory();return;}
 body.innerHTML=visible.map(id=>{
  const cache=ommHistoryCache[id]||{},s=cache.items?.[0],reentry=ommReentryCache[id];
  const state=reentry?.reentry_confirmed?'REENTERED':reentry?.reentry_type==='Pending'?'PENDING':reentry?'ACTIVE':'—';
  const stateColor=reentry?.reentry_confirmed?'#34d399':reentry?.reentry_type==='Pending'?'#fb923c':'#94a3b8';
  return '<tr class="'+(id===selectedOmmId?'omm-selected':'')+'" onclick="selectOmmObject('+id+')"><td class="omm-mono">'+id+'</td><td>'+ommEscape(s?.object_name||('NORAD '+id))+'</td><td><strong style="color:'+stateColor+'">'+state+'</strong></td><td>'+String(cache.total??'…')+'</td><td>'+ommEscape(s?.epoch_utc||'-')+'</td><td>'+ommEscape(s?.captured_at_utc||'-')+'</td><td>'+ommEscape(s?.source||'-')+'</td><td><button class="omm-delete" onclick="event.stopPropagation();removeOmmObject('+id+')">ลบ</button></td></tr>';
 }).join('');
 renderOmmHistory();
}
async function selectOmmObject(id){id=String(id);if(!ommObjects.includes(id))return;selectedOmmId=id;renderOmmDatabase();await loadOmmHistory(id,false);await checkOmmReentry();}
async function removeOmmObject(id){
 id=String(id);if(!confirm('ลบ NORAD '+id+' และประวัติ OMM ทั้งหมดจากฐานข้อมูล DE-ORBIT หรือไม่?'))return;
 try{await ommApi('/api/v1/omm/catalog/'+id,{method:'DELETE'});ommObjects=ommObjects.filter(x=>x!==id);delete ommHistoryCache[id];if(selectedOmmId===id)selectedOmmId=ommObjects[0]||'';renderOmmDatabase();if(selectedOmmId)await loadOmmHistory(selectedOmmId,false);setText('ommDbStatus','ลบ NORAD '+id+' และประวัติแล้ว');}
 catch(e){setText('ommDbStatus',e.message);}
}
async function loadOmmHistory(id,append=false){
 if(!id)return;
 const current=ommHistoryCache[id]||{items:[],total:0,offset:0,has_more:false};
 const offset=append?current.offset:0;
 try{
  const data=await ommApi('/api/v1/omm/'+id+'/history?limit='+OMM_PAGE_SIZE+'&offset='+offset);
  const items=append?current.items.concat(data.items||[]):(data.items||[]);
  ommHistoryCache[id]={items,total:data.total||0,offset:offset+(data.items||[]).length,has_more:!!data.has_more};
  renderOmmDatabase();
  if(!append)await loadOmmChartHistory(id);
 }catch(e){setText('ommDbStatus',e.message);}
}
async function loadOmmChartHistory(id){
 if(!id)return;
 try{
  let offset=0,all=[],hasMore=true;
  while(hasMore){
   const page=await ommApi('/api/v1/omm/'+id+'/history?limit='+OMM_CHART_PAGE_SIZE+'&offset='+offset);
   const batch=page.items||[];
   all=all.concat(batch);
   offset+=batch.length;
   hasMore=!!page.has_more&&batch.length>0;
  }
  ommChartCache[id]=all;
  if(id===selectedOmmId)renderOmmCharts(id);
 }catch(e){
  if(id===selectedOmmId)setText('ommChartStatus','โหลดข้อมูลกราฟไม่สำเร็จ: '+e.message);
 }
}
function renderOmmCharts(id){
 if(typeof Chart==='undefined'){setText('ommChartStatus','ไม่พบ Chart.js');return;}
 const snapshots=(ommChartCache[id]||[]).slice().sort((a,b)=>new Date(a.epoch_utc)-new Date(b.epoch_utc));
 const points=snapshots.map(x=>{
  const f=x.omm_fields||{},mm=ommNum(f,'MEAN_MOTION'),ecc=ommNum(f,'ECCENTRICITY');
  let perigee=null,apogee=null;
  if(mm>0&&ecc!=null&&ecc>=0&&ecc<1){
   const n=mm*2*Math.PI/86400,a=Math.cbrt(398600.4418/(n*n));
   perigee=a*(1-ecc)-6378.137;apogee=a*(1+ecc)-6378.137;
  }
  return{label:new Date(x.epoch_utc).toLocaleString('th-TH',{day:'numeric',month:'short',year:'2-digit'}),perigee,apogee,
   inclination:ommNum(f,'INCLINATION'),eccentricity:ecc,meanMotion:mm,raan:ommNum(f,'RA_OF_ASC_NODE','RAAN'),bstar:ommNum(f,'BSTAR')};
 });
 const baseOptions={responsive:true,maintainAspectRatio:false,interaction:{mode:'index',intersect:false},
  plugins:{legend:{labels:{color:'#cbd5e1',boxWidth:12}},tooltip:{callbacks:{label:c=>c.dataset.label+': '+(Number.isFinite(c.parsed.y)?c.parsed.y.toPrecision(7):'ไม่มีข้อมูล')}}},
  scales:{x:{ticks:{color:'#94a3b8',maxRotation:45},grid:{color:'rgba(148,163,184,.12)'}},
   y:{ticks:{color:'#94a3b8'},grid:{color:'rgba(148,163,184,.12)'}}}};
 const specs=[
  {id:'ommAltitudeChart',title:'Perigee / Apogee altitude (km)',sets:[{label:'Perigee',key:'perigee',color:'#38bdf8'},{label:'Apogee',key:'apogee',color:'#a78bfa'}]},
  {id:'ommInclinationChart',title:'Inclination (deg)',sets:[{label:'Inclination',key:'inclination',color:'#34d399'}]},
  {id:'ommEccentricityChart',title:'Eccentricity',sets:[{label:'Eccentricity',key:'eccentricity',color:'#fbbf24'}]},
  {id:'ommMeanMotionChart',title:'Mean Motion (rev/day)',sets:[{label:'Mean Motion',key:'meanMotion',color:'#fb923c'}]},
  {id:'ommRaanChart',title:'RAAN (deg)',sets:[{label:'RAAN',key:'raan',color:'#f472b6'}]},
  {id:'ommBstarChart',title:'BSTAR',sets:[{label:'BSTAR',key:'bstar',color:'#c084fc'}]}
 ];
 for(const spec of specs){
  const canvas=document.getElementById(spec.id);if(!canvas)continue;
  if(ommCharts[spec.id])ommCharts[spec.id].destroy();
  ommCharts[spec.id]=new Chart(canvas.getContext('2d'),{type:'line',
   data:{labels:points.map(p=>p.label),datasets:spec.sets.map(set=>({label:set.label,data:points.map(p=>p[set.key]),borderColor:set.color,backgroundColor:set.color+'22',tension:.2,fill:false,spanGaps:false,pointRadius:points.length<30?3:0,borderWidth:2}))},
   options:{...baseOptions,plugins:{...baseOptions.plugins,title:{display:true,text:spec.title,color:'#e2e8f0',font:{size:12,weight:'600'}},tooltip:baseOptions.plugins.tooltip}}
  });
 }
 setText('ommChartStatus',snapshots.length+' Snapshots · แสดง '+points.length+' จุด');
}
async function loadOlderOmmHistory(){if(selectedOmmId)await loadOmmHistory(selectedOmmId,true);}
function renderOmmHistory(){
 const body=document.getElementById('ommHistoryRows');if(!body)return;
 const cache=ommHistoryCache[selectedOmmId]||{items:[],total:0,offset:0,has_more:false};
 const h=cache.items||[],s=h[0],f=s?.omm_fields||{};
 setText('ommSelectedTitle',selectedOmmId?'NORAD '+selectedOmmId+' · OMM HISTORY':'OBJECT HISTORY');
 setText('ommSelectedSub',s?.object_name||'เลือกวัตถุจากตารางด้านบนเพื่อดูประวัติ');
 setText('ommStatCount',String(cache.total||0));setText('ommStatMotion',ommFmt(ommNum(f,'MEAN_MOTION'),8));
 setText('ommStatInc',ommFmt(ommNum(f,'INCLINATION'),6)+'°');setText('ommStatEcc',ommFmt(ommNum(f,'ECCENTRICITY'),9));
 if(!h.length){body.innerHTML='<tr><td colspan="11" class="omm-empty">ยังไม่มีประวัติ OMM ของวัตถุนี้</td></tr>';setText('ommRawJson','ยังไม่ได้เลือก Snapshot');}
 else{
  body.innerHTML=h.map(x=>{const q=x.omm_fields||{};return '<tr><td>'+ommEscape(x.captured_at_utc)+'</td><td>'+ommEscape(x.epoch_utc)+'</td><td>'+ommFmt(ommNum(q,'MEAN_MOTION'),8)+'</td><td>'+ommFmt(ommNum(q,'ECCENTRICITY'),9)+'</td><td>'+ommFmt(ommNum(q,'INCLINATION'),6)+'</td><td>'+ommFmt(ommNum(q,'RA_OF_ASC_NODE','RAAN'),6)+'</td><td>'+ommFmt(ommNum(q,'ARG_OF_PERICENTER','ARG_OF_PERICENTRE'),6)+'</td><td>'+ommFmt(ommNum(q,'MEAN_ANOMALY'),6)+'</td><td>'+ommFmt(ommNum(q,'BSTAR'),8)+'</td><td>'+ommEscape(x.source)+'</td><td><button class="omm-view" onclick="showOmmSnapshot('+x.id+')">ดู JSON</button></td></tr>';}).join('');
  showOmmSnapshot(h[0].id);
 }
 const older=document.getElementById('ommOlderBtn');if(older)older.disabled=!cache.has_more;
 setText('ommPageInfo',cache.offset+' / '+cache.total+' รายการที่โหลด/ทั้งหมด');
}
function showOmmSnapshot(snapshotId){
 const all=ommHistoryCache[selectedOmmId]?.items||[],s=all.find(x=>String(x.id)===String(snapshotId));
 setText('ommRawJson',s?JSON.stringify(s.raw_response,null,2):'ไม่พบ Snapshot ในหน้าที่โหลด');
}

function renderOmmReentryStatus(data){
 const target=document.getElementById('ommReentryResult');if(!target)return;
 if(!data){target.textContent='ยังไม่มีข้อมูล';return;}
 const confirmed=!!data.reentry_confirmed;
 const pending=!confirmed&&data.reentry_type==='Pending';
 const tip=data.latest_tip||data.latest_prediction||null;
 const record=data.decay_record||data.satcat_record||null;
 const cells=confirmed||pending?[
  ['Decay Epoch (Space-Track decay)',data.decay_date||record?.DECAY_EPOCH||record?.DECAY_DATE||record?.DECAY||'-'],
  ['Decay Message Epoch',record?.MSG_EPOCH??'-'],
  ['Source',data.confirmation_source||'Space-Track class/decay'],
  ['Latest TIP Message Epoch',tip?.MSG_EPOCH??'-'],
  ['TIP Predicted Decay Epoch',tip?.DECAY_EPOCH??'-'],
  ['Prediction Window',tip?.WINDOW!=null?tip.WINDOW+' นาที':'-'],
  ['Predicted Latitude',tip?.LAT!=null?tip.LAT+'°':'-'],
  ['Predicted Longitude',tip?.LON!=null?tip.LON+'°':'-']
 ]:[
  ['TIP Message Epoch',tip?.MSG_EPOCH??'-'],
  ['Predicted Decay Epoch',tip?.DECAY_EPOCH??'-'],
  ['RCS',tip?.RCS??'-'],
  ['Source',tip?.SOURCE||'TIP_msg'],
  ['Type','Prediction']
 ];
 target.innerHTML='<div style="color:'+(confirmed?'#34d399':pending?'#fb923c':'#fbbf24')+';font-weight:700;margin-bottom:8px">'+
  (confirmed?'ยืนยัน Re-entry แล้ว · Historical':pending?'พบ Decay record แต่วันที่ยังอยู่ในอนาคต/ไม่ถูกต้อง · Pending':'ยังเป็นการคาดการณ์ · Prediction')+' · '+ommEscape(data.object_name||('NORAD '+data.norad_id))+'</div>'+
  '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px">'+
  cells.map(c=>'<div style="background:#0b1728;border:1px solid #26364d;border-radius:8px;padding:9px"><small style="display:block;color:#94a3b8">'+ommEscape(c[0])+'</small><strong style="display:block;overflow-wrap:anywhere">'+ommEscape(c[1])+'</strong></div>').join('')+
  '</div><p style="margin-top:8px">แหล่งข้อมูล: Space-Track class/'+(confirmed?'decay':'tip')+' · ตรวจสอบล่าสุด '+ommEscape(data.checked_at_utc||'-')+
  ((confirmed||pending)?(tip?' · TIP ล่าสุดจัดเก็บ '+ommEscape(data.tip_checked_at_utc||'-'):' · ไม่มี TIP ล่าสุด'):(pending?' · รอวันที่ Decay/หลักฐานยืนยัน':' · ยังไม่บันทึกเป็น Re-entry ที่ยืนยันแล้ว'))+'</p>';
}
async function checkOmmReentry(){
 const id=selectedOmmId;if(!id)return;
 const button=document.getElementById('ommReentryCheckBtn'),target=document.getElementById('ommReentryResult');
 if(button){button.disabled=true;button.textContent='กำลังตรวจสอบ…';}
 if(target)target.textContent='กำลังตรวจสอบ SATCAT และ TIP จาก Space-Track…';
 try{
  const data=await ommApi('/api/v1/reentry/'+encodeURIComponent(id)+'?force=true');
  ommReentryCache[id]=data;renderOmmDatabase();renderOmmReentryStatus(data);
 }catch(e){if(target)target.textContent='ตรวจสอบไม่สำเร็จ: '+e.message;}
 finally{if(button){button.disabled=false;button.textContent='ตรวจสอบ Re-entry';}}
}

async function refreshOmmObject(id,force=false,deferCatalog=false){
 if(!id)return;
 const status=document.getElementById('ommDbStatus');
 try{
  if(status)status.textContent='กำลังตรวจสอบ Re-entry ของ NORAD '+id+'…';
  const reentry=await ommApi('/api/v1/reentry/'+encodeURIComponent(id));
  ommReentryCache[String(id)]=reentry;
  if(String(id)===selectedOmmId)renderOmmReentryStatus(reentry);
  renderOmmDatabase();
  if(reentry.reentry_confirmed){
   if(!deferCatalog)await loadOmmCatalog();
   if(status)status.textContent='NORAD '+id+' · ยืนยัน Re-entry แล้ว ('+(reentry.decay_date||'ไม่ระบุวันที่')+') · ข้ามการดึง OMM และหยุดติดตาม';
   return;
  }
  if(status)status.textContent='ยังไม่ยืนยัน Re-entry · กำลังตรวจสอบ OMM ของ NORAD '+id+'…';
  const result=await ommApi('/api/v1/omm/'+encodeURIComponent(id),{method:'GET'});
  if(deferCatalog){
   if(String(id)===selectedOmmId)await loadOmmHistory(id,false);
   else{
    const latest=await ommApi('/api/v1/omm/'+id+'/history?limit=1&offset=0');
    ommHistoryCache[id]={items:latest.items||[],total:latest.total||0,offset:(latest.items||[]).length,has_more:(latest.total||0)>1};
    renderOmmDatabase();
   }
  }else{await loadOmmCatalog();}
  if(status){
   if(result.snapshot_status==='cached')status.textContent='NORAD '+id+' · ใช้ข้อมูล OMM ในแคช';
   else if(result.snapshot_saved)status.textContent='NORAD '+id+' · พบข้อมูลเปลี่ยนแปลง บันทึก Snapshot ใหม่แล้ว';
   else status.textContent='NORAD '+id+' · ข้อมูลไม่เปลี่ยน ไม่บันทึก Snapshot ซ้ำ';
  }
 }catch(e){
  if(status)status.textContent='NORAD '+id+' · ตรวจสอบ Re-entry/OMM ไม่สำเร็จ: '+e.message+' · พักการอัปเดตรอบนี้เพื่อป้องกันการติดตามต่อโดยไม่ทราบสถานะ';
 }
}
async function refreshAll(force=false){
 if(ommBusy)return;
 const ids=ommObjects.slice();
 if(!ids.length){setText('ommDbStatus','ไม่มีวัตถุใน CATALOG WATCHLIST');return;}
 ommBusy=true;
 const button=Array.from(document.querySelectorAll('.omm-controls button')).find(b=>b.textContent.includes('อัปเดตทั้งหมด'));
 const panel=document.getElementById('ommUpdateProgress');
 const phase=document.getElementById('ommUpdatePhase');
 const count=document.getElementById('ommUpdateCount');
 const bar=document.getElementById('ommUpdateBar');
 const detail=document.getElementById('ommUpdateDetail');
 const show=(done,total,label,extra)=>{
  const pct=total?Math.round(done/total*100):0;
  if(panel)panel.style.display='block';
  if(phase)phase.textContent=label;
  if(count)count.textContent=done+'/'+total;
  if(bar)bar.style.width=pct+'%';
  if(detail)detail.textContent=extra||'';
 };
 try{
  if(button){button.disabled=true;button.textContent='กำลังอัปเดต…';}
  show(0,ids.length,'กำลังเริ่มงานเบื้องหลัง','ตรวจสอบสถานะ Re-entry ก่อนดึง OMM');
  setText('ommDbStatus','กำลังเริ่ม Background Update · '+ids.length+' วัตถุ');
  const started=await ommApi('/api/v1/omm/batch/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({catalog_ids:ids.map(Number),force:!!force})});
  let job=null;
  while(true){
   await new Promise(resolve=>setTimeout(resolve,1200));
   job=await ommApi('/api/v1/omm/batch/jobs/'+encodeURIComponent(started.job_id));
   const values=Object.values(job.items||{});
   const done=Number(job.completed||0),total=Number(job.total||ids.length);
   const success=values.filter(x=>x.status==='success').length;
   const skipped=values.filter(x=>x.status==='skipped_reentered').length;
   const errors=values.filter(x=>x.status==='error').length;
   const label=job.phase==='checking_reentry'?'กำลังตรวจสอบ Re-entry':job.phase==='fetching_omm'?'กำลังดึง OMM แบบกลุ่ม':job.done?'เสร็จสิ้น':'กำลังประมวลผล';
   show(done,total,label,'สำเร็จ '+success+' · หยุดติดตาม '+skipped+' · ผิดพลาด '+errors+' · '+(job.phase==='fetching_omm'?'กำลังใช้ Space-Track bulk query':''));
   setText('ommDbStatus',label+' · '+done+'/'+total+' วัตถุ');
   if(job.done)break;
  }
  await loadOmmCatalog();
  const values=Object.values(job.items||{});
  const success=values.filter(x=>x.status==='success').length;
  const skipped=values.filter(x=>x.status==='skipped_reentered').length;
  const errors=values.filter(x=>x.status==='error').length;
  show(job.total,job.total,'อัปเดตเสร็จแล้ว','สำเร็จ '+success+' · ยืนยัน Re-entry/ข้าม '+skipped+' · ผิดพลาด '+errors);
  setText('ommDbStatus','Update All เสร็จแล้ว · สำเร็จ '+success+' · ยืนยัน Re-entry '+skipped+' · ผิดพลาด '+errors+' · '+new Date().toLocaleString('th-TH'));
  if(selectedOmmId)await loadOmmHistory(selectedOmmId,false);
 }catch(e){
  setText('ommDbStatus','Update All ไม่สำเร็จ: '+e.message+' · ข้อมูลเดิมยังคงอยู่');
  show(0,ids.length,'อัปเดตไม่สำเร็จ',e.message);
 }finally{
  ommBusy=false;
  if(button){button.disabled=false;button.textContent='อัปเดตทั้งหมด';}
 }
}
function addOmmObject(){
 const input=document.getElementById('ommNewId'),id=String(input.value||'').trim();
 if(!/^\d{1,6}$/.test(id)||Number(id)<1||Number(id)>999999){alert('NORAD ID ต้องเป็นตัวเลข 1–999999');return;}
 selectedOmmId=id;input.value='';refreshOmmObject(id,true);
}
async function exportOmmHistory(requestedId=selectedOmmId){
 const id=String(requestedId||'').trim();
 if(!/^\d{1,6}$/.test(id)){setText('ommDbStatus','กรุณาเลือกวัตถุจาก CATALOG WATCHLIST ก่อนส่งออก');return;}
 try{
  setText('ommDbStatus','กำลังส่งออกเฉพาะ NORAD '+id+'…');
  let offset=0,items=[],hasMore=true;
  while(hasMore){
   const page=await ommApi('/api/v1/omm/'+encodeURIComponent(id)+'/history?limit=500&offset='+offset);
   const batch=(page.items||[]).filter(x=>String(x.norad_id)===id);
   items=items.concat(batch);
   offset+=((page.items||[]).length);
   hasMore=!!page.has_more&&(page.items||[]).length>0;
  }
  if(items.some(x=>String(x.norad_id)!==id))throw new Error('ตรวจพบข้อมูลต่าง NORAD ป้องกันการส่งออกไฟล์ผิดวัตถุ');
  const payload={schema:'de-orbit-omm-history-v2',exported_at_utc:new Date().toISOString(),selected_norad_id:Number(id),objects:[{norad_id:Number(id),snapshots:items}]};
  const blob=new Blob([JSON.stringify(payload,null,2)],{type:'application/json'}),url=URL.createObjectURL(blob),a=document.createElement('a');
  a.href=url;a.download='de-orbit-omm-'+id+'-history.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  setText('ommDbStatus','ส่งออกเฉพาะ NORAD '+id+' สำเร็จ · '+items.length+' Snapshots');
 }catch(e){setText('ommDbStatus','ส่งออกไม่สำเร็จ: '+e.message);}
}
window.checkOmmReentry=checkOmmReentry;
window.addOmmObject=addOmmObject;window.selectOmmObject=selectOmmObject;window.removeOmmObject=removeOmmObject;
window.refreshOmmObject=refreshOmmObject;window.showOmmSnapshot=showOmmSnapshot;window.exportOmmHistory=exportOmmHistory;
window.refreshAll=refreshAll;window.loadOlderOmmHistory=loadOlderOmmHistory;
document.addEventListener('DOMContentLoaded',()=>{ommInitDatabase();setInterval(()=>refreshAll(true),30*60000);});
