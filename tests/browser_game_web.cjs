/* Optional UI contract smoke: browser and mock HTTP only; no Telegram data. */
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');
const root=path.resolve(__dirname,'../adkiller/game_web');
const init='query_id=fixture&auth_date=1&hash=mock';
const kinds=Object.entries({landlord:'斗地主',sichuan:'四川麻将',guangdong:'广东麻将',guandan:'掼蛋',paodekuai:'跑得快',tractor:'升级'}).map(([id,label])=>({id,label,capacity:['landlord','paodekuai'].includes(id)?3:4}));
const players=[{seat:0,name:'我'},{seat:1,name:'东家'},{seat:2,name:'西家'}];
const waiting={id:'room01',kind:'landlord',chat_id:'-100123',revision:1,phase:'waiting',seat:0,host:true,capacity:3,players};
const playing={...waiting,phase:'playing',revision:2,deadline:Math.floor(Date.now()/1000)+90,game:{
  phase:'play',status:'请出牌',turn:0,finished:false,hand:[{id:'a',label:'A♠'},{id:'b',label:'2♥'}],
  players:players.map((p,i)=>({...p,count:i?17:2,label:p.name})),table:[],actions:[{label:'出牌',action:{type:'play'},select:{min:1,max:2}}],result:null
}};
(async()=>{
  const browser=await chromium.launch({executablePath:process.env.CHROMIUM||'/usr/bin/chromium',headless:true,args:['--no-sandbox']});
  try {
    const page=await browser.newPage({viewport:{width:390,height:844}});
    let current=null,visible=false,moves=0;
    await page.route('https://telegram.org/js/telegram-web-app.js',r=>r.fulfill({contentType:'application/javascript',body:'window.Telegram={WebApp:{initData:'+JSON.stringify(init)+',ready(){},expand(){}}}'}));
    await page.route('https://game.example/**',async r=>{
      const u=new URL(r.request().url());
      if(u.pathname==='/games/api'){
        assert.equal(r.request().headers()['x-telegram-init-data'],init);
        const req=r.request().postDataJSON();assert.equal(req.chat_id,'-100123');
        const base={ok:true,chat_id:'-100123',kinds,lobby:[]};
        if(req.op==='create'){assert.equal(req.kind,'landlord');current=waiting;}
        if(req.op==='start'){assert.equal(req.room_id,'room01');assert.equal(req.revision,1);current=playing;}
        if(req.op==='move'){
          assert.deepEqual(req.action,{type:'play',cards:['a']});assert.equal(req.revision,2);moves++;
          current={...playing,revision:3,game:{...playing.game,turn:1,status:'等待下家',hand:[playing.game.hand[1]],actions:[]}};
        }
        if(req.op==='visibility')visible=req.visible;
        if(req.op==='history'||req.op==='visibility')return r.fulfill({json:{...base,history:[],rank_visible:visible,leaderboard:visible?[{name:'我',wins:1,played:2}]:[]}});
        if(req.op==='leave')current=null;
        return r.fulfill({json:{...base,...(current?{room:current}:{})}});
      }
      const f=u.pathname.endsWith('/')?'index.html':path.basename(u.pathname);
      const contentType=f.endsWith('.css')?'text/css':f.endsWith('.js')?'application/javascript':'text/html';
      await r.fulfill({contentType,body:readFileSync(path.join(root,f))});
    });
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    await page.goto('https://game.example/games/?chat=-100123');
    await page.getByRole('heading',{name:'斗地主',exact:true}).waitFor();
    assert.equal(await page.locator('.game').count(),6);
    await page.getByRole('button',{name:'我的战绩'}).click();
    await page.getByRole('button',{name:'公开我的战绩'}).click();
    await page.getByRole('button',{name:'隐藏我的战绩'}).waitFor();
    assert.equal(await page.locator('#leaderboard').textContent(),'1. 我1 胜 / 2 局');
    await page.getByRole('button',{name:'返回大厅'}).click();
    await page.getByRole('button',{name:'创建牌桌'}).first().click();
    await page.getByRole('button',{name:'开始游戏'}).click();
    await page.locator('#hand [data-card="a"]').waitFor();
    assert.equal(await page.getByRole('button',{name:'出牌',exact:true}).isEnabled(),false);
    await page.locator('#hand [data-card="a"]').click();
    await page.getByRole('button',{name:'出牌',exact:true}).click();
    await page.getByText('等待下家',{exact:true}).waitFor();
    assert.equal(moves,1);assert.equal(await page.locator('#hand [data-card]').count(),1);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
    assert.deepEqual(errors,[]);
    if(process.env.SCREENSHOT)await page.screenshot({path:process.env.SCREENSHOT,fullPage:true});
    // Direct-open outside Telegram must not send an API request.
    const outside=await browser.newPage();let calls=0;
    await outside.route('https://telegram.org/js/telegram-web-app.js',r=>r.fulfill({body:''}));
    await outside.route('https://game.example/**',r=>{
      if(r.request().url().endsWith('/api')){calls++;return r.abort();}
      const urlPath=new URL(r.request().url()).pathname;
      const f=urlPath.endsWith('/')?'index.html':path.basename(urlPath);
      return r.fulfill({contentType:f.endsWith('.js')?'application/javascript':f.endsWith('.css')?'text/css':'text/html',body:readFileSync(path.join(root,f))});
    });
    await outside.goto('https://game.example/games/');
    await outside.getByRole('heading',{name:'从 Telegram 进入棋牌大厅'}).waitFor();
    assert.equal(calls,0);
    console.log('Mock API browser flow passed (auth header, rooms, selection/revision, rank visibility, mobile overflow, unauthenticated gate).');
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
