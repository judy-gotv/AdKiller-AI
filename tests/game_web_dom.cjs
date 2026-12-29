/* Dependency-free mocked DOM/API test – checks real app event handlers, not browser rendering. */
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
class Element {
  constructor(tag='div') {this.tagName=tag;this.childNodes=[];this.dataset={};this.attributes={};this.events={};this.hidden=false;this.disabled=false;this._text='';}
  set textContent(s){this._text=String(s);this.childNodes=[];}
  get textContent(){return this._text+this.childNodes.map(x=>x.textContent).join('');}
  append(...children){this.childNodes.push(...children);}
  replaceChildren(...children){this._text='';this.childNodes=[...children];}
  setAttribute(k,v){this.attributes[k]=String(v);}
  addEventListener(k,fn){this.events[k]=fn;}
  click(){if(!this.disabled)this.events.click?.({preventDefault(){}});}
  querySelectorAll(selector){
    const match=n=>selector==='button'?n.tagName==='button':selector==='[data-action]'?n.dataset.action!==undefined:false;
    return this.childNodes.flatMap(n=>[...(match(n)?[n]:[]),...n.querySelectorAll(selector)]);
  }
}
const file=path.resolve(__dirname,'../adkiller/game_web/app.js');
const ids=[...fs.readFileSync(path.resolve(__dirname,'../adkiller/game_web/index.html'),'utf8').matchAll(/id="([^"]+)"/g)].map(m=>m[1]);
const mockInit='auth_date=1&hash=fixture';
const players=[{seat:0,name:'me'},{seat:1,name:'p1'},{seat:2,name:'p2'}];
const waiting={id:'room01',kind:'landlord',chat_id:'-100123',revision:1,phase:'waiting',seat:0,host:true,capacity:3,players};
const game={phase:'play',status:'请出牌',turn:0,finished:false,hand:[{id:'a',label:'A♠'},{id:'b',label:'2♥'}],players:players.map((p,i)=>({...p,count:i?17:2,label:p.name})),table:[],actions:[{label:'出牌',action:{type:'play'},select:{min:1,max:2}}],result:null};
function launch(init){
  const byId=Object.fromEntries(ids.map(id=>[id,new Element()]));let calls=[],current=null,visible=false;
  const document={getElementById:id=>byId[id],createElement:tag=>new Element(tag),addEventListener(){},hidden:false};
  const context={document,location:{search:'?chat=-100123',href:'https://game.example/games/?chat=-100123'},history:{replaceState(){}},navigator:{},Telegram:{WebApp:{initData:init,ready(){},expand(){}}},URL,URLSearchParams,AbortController,setTimeout:()=>1,clearTimeout(){},setInterval(){},Date,console,fetch:async(url,opts)=>{
    assert.equal(String(url),'https://game.example/games/api');assert.equal(opts.headers['X-Telegram-Init-Data'],mockInit);
    const req=JSON.parse(opts.body);assert.equal(req.chat_id,'-100123');calls.push(req);
    const base={ok:true,chat_id:'-100123',kinds:[{id:'landlord',capacity:3},{id:'sichuan',capacity:4},{id:'guangdong',capacity:4},{id:'guandan',capacity:4},{id:'paodekuai',capacity:3},{id:'tractor',capacity:4}],lobby:[]};
    if(req.op==='create')current=waiting;
    if(req.op==='start'){assert.equal(req.revision,1);current={...waiting,phase:'playing',revision:2,game};}
    if(req.op==='move'){assert.deepEqual(req.action,{type:'play',cards:['a']});assert.equal(req.revision,2);current={...current,revision:3,game:{...game,turn:1,hand:[game.hand[1]],actions:[]}};}
    if(req.op==='visibility')visible=req.visible;
    const data=['history','visibility'].includes(req.op)?{...base,history:[],rank_visible:visible,leaderboard:visible?[{name:'me',wins:1,played:2}]:[]}:current?{...base,room:current}:base;
    return {ok:true,json:async()=>data};
  }};
  vm.runInNewContext(fs.readFileSync(file,'utf8'),context);
  return {byId,calls};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const outside=launch('');
  await tick();assert.equal(outside.byId.gate.hidden,false);assert.equal(outside.calls.length,0);
  const {byId,calls}=launch(mockInit);
  await tick();assert.equal(byId.games.childNodes.length,6);
  byId['show-history'].click();await tick();byId.visibility.click();await tick();assert.match(byId.leaderboard.textContent,/me1 胜/);
  byId['history-back'].click();
  const create=byId.games.childNodes[0].querySelectorAll('button')[0];create.click();await tick();assert.equal(byId.waiting.hidden,false);
  byId['start-room'].click();await tick();assert.equal(byId.playing.hidden,false);
  const play=byId.actions.querySelectorAll('button')[0];assert.equal(play.disabled,true);
  byId.hand.childNodes[0].click();assert.equal(play.disabled,false);play.click();await tick();
  assert.equal(byId.hand.childNodes.length,1);assert.equal(calls.filter(x=>x.op==='move').length,1);assert.equal(byId.actions.querySelectorAll('button').length,0);
  console.log('Mock DOM contract passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
