/* Real HTTP service, real JS/CSS, synthetic Telegram identities/SDK only. */
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const crypto=require('node:crypto');
const {chromium}=require('playwright');
const path=require('node:path');
const root=path.resolve(__dirname,'..');
const token='12345:synthetic';
function signed(uid,startParam) {
  const fields={auth_date:String(Math.floor(Date.now()/1000)),query_id:'fixture-'+uid,user:JSON.stringify({id:uid,first_name:'玩家'+uid})};
  if(startParam)fields.start_param=startParam;
  const check=Object.keys(fields).sort().map(k=>k+'='+fields[k]).join('\n');
  fields.hash=crypto.createHmac('sha256',crypto.createHmac('sha256','WebAppData').update(token).digest()).update(check).digest('hex');
  return new URLSearchParams(fields).toString();
}
(async()=>{
  const server=spawn(process.env.PYTHON||'python',['tests/game_web_fixture.py'],{cwd:root,env:process.env,stdio:['ignore','pipe','pipe']});
  let err='';
  server.stderr.on('data',d=>err+=d.toString());
  let browser;
  try {
    const port=await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(Error('Fixture startup timed out: '+err)),15000);
      let buf='';
      server.stdout.on('data',d=>{buf+=d; if(buf.includes('\n')){clearTimeout(timer);try{resolve(JSON.parse(buf.split('\n')[0]).port)}catch(e){reject(e)}}});
      server.once('exit',c=>{clearTimeout(timer);reject(Error('Fixture exit '+c+': '+err))});
    });
    browser=await chromium.launch({executablePath:process.env.CHROMIUM||undefined,headless:true,args:['--no-sandbox']});
    const errors=[];
    async function prepareClient(uid,cid,rid,desktop=false,{sdkBlocked=false,rawInit=null}={}){
      const p=await browser.newPage({viewport:desktop?{width:1200,height:850}:{width:390,height:844}});
      p.on('pageerror',e=>errors.push(e.message));
      await p.addInitScript(()=>{Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async v=>{window.__copiedInvite=v}}});});
      await p.route('https://telegram.org/js/telegram-web-app.js',r=>{
        if(sdkBlocked)return; // Deliberately never deliver the external script.
        return r.fulfill({contentType:'application/javascript',body:
          'window.Telegram={WebApp:{initData:'+JSON.stringify(signed(uid))+',ready(){},expand(){}}}' });
      });
      await p.route('https://game.example/**',async r=>{
        const rq=r.request(),u=new URL(rq.url());
        const res=await fetch('http://127.0.0.1:'+port+u.pathname+u.search,{
          method:rq.method(),headers:{...(rq.method()==='POST'?{'Content-Type':'application/json','X-Telegram-Init-Data':rq.headers()['x-telegram-init-data'],'Origin':'https://game.example'}:{})},
          ...(rq.method()==='POST'?{body:rq.postData()}:{}),
        });
        const headers={};
        for(const [k,v] of res.headers.entries())if(!['content-length','transfer-encoding','connection','content-encoding'].includes(k))headers[k]=v;
        await r.fulfill({status:res.status,headers,body:Buffer.from(await res.arrayBuffer())});
      });
      const hash=rawInit===null?'':'#'+new URLSearchParams({tgWebAppData:rawInit,tgWebAppVersion:'8.0',tgWebAppPlatform:'tdesktop'});
      await p.goto('https://game.example/games/'+(cid?'?chat='+cid+(rid?'&room='+rid:''):'')+hash,{waitUntil:'commit'});
      return p;
    }
    async function client(uid,cid,rid,desktop=false){
      const p=await prepareClient(uid,cid,rid,desktop);
      await p.getByRole('heading',{name:'斗地主',exact:true}).waitFor();
      if(rid){await p.getByRole('button',{name:'确认加入'}).click();await p.getByText('等待玩家',{exact:true}).waitFor();}
      return p;
    }
    async function create(kind,cid,n,desktop=false){
      const p=await client(1,cid,null,desktop);
      const tile=p.locator('.game').filter({has:p.getByRole('heading',{name:kind,exact:true})});
      await tile.getByRole('button',{name:'创建牌桌'}).click();
      await p.getByRole('button',{name:'开始游戏'}).waitFor();
      const rid=new URL(p.url()).searchParams.get('room');
      assert.match(rid,/^[0-9a-f]{24}$/);
      const others=[];
      for(let uid=2;uid<=n;uid++)others.push(await client(uid,cid,rid,desktop));
      await p.getByRole('button',{name:'开始游戏'}).click();
      await p.locator('#hand [data-card]').first().waitFor();
      return [p,...others];
    }
    // Real server, deliberately stalled Telegram SDK: a valid signed launch fragment
    // must operate without waiting for the external network. No auth bypass.
    const blocked=await prepareClient(4,'-10023456',null,true,{sdkBlocked:true,rawInit:signed(4)});
    await blocked.getByRole('heading',{name:'斗地主',exact:true}).waitFor({timeout:5000});
    assert.equal(await blocked.locator('#connection-text').textContent(),'已连接');
    await blocked.close();
    const unsigned=await prepareClient(4,'-10023456',null,true,{sdkBlocked:true});
    await unsigned.getByRole('heading',{name:'从 Telegram 进入棋牌大厅'}).waitFor({timeout:5000});
    assert.equal(await unsigned.locator('#connection-text').textContent(),'未登录');
    await unsigned.close();
    const invalid=await prepareClient(4,'-10023456',null,true,{sdkBlocked:true,rawInit:signed(4).replace(/hash=[0-9a-f]+/,'hash='+'0'.repeat(64))});
    await invalid.getByText('Telegram 登录校验失败，请重新打开',{exact:true}).waitFor({timeout:5000});
    assert.equal(await invalid.locator('.game').count(),0);
    assert.equal(await invalid.locator('#connection-text').textContent(),'身份或大厅校验失败');
    await invalid.close();
    console.log('Blocked SDK, signed launch fallback, unauthenticated gate and invalid signature verified.');

    // Exact card mode links from the unified group directory do not create a
    // room or take an unrelated seat; they select the intended mode.
    for(const [id,label] of Object.entries({landlord:"斗地主",sichuan:"四川麻将",guangdong:"广东麻将",guandan:"掼蛋",paodekuai:"跑得快",tractor:"升级（拖拉机）"})){
      const page=await prepareClient(4,null,null,false,{sdkBlocked:true,rawInit:signed(4,"games_10023456_k_"+id)});
      await page.getByRole("heading",{name:label+"专区",exact:true}).waitFor();
      assert.equal(await page.locator(".game").count(),1);
      await page.getByRole("heading",{name:label,exact:true}).waitFor();
      await page.getByRole("button",{name:"查看全部棋牌"}).click();
      assert.equal(await page.locator(".game").count(),6);
      await page.close();
    }
    console.log("All six exact card mode links target the selected lobby without creating a room.");
    // A signed Main Mini App room invitation opens the exact table, not the
    // lobby or an unrelated room. Group membership remains server-verified.
    const h=await client(1,'-10023456',null);
    await h.locator('.game').filter({has:h.getByRole('heading',{name:'斗地主',exact:true})}).getByRole('button',{name:'创建牌桌'}).click();
    await h.getByRole('button',{name:'开始游戏'}).waitFor();
    const invite=new URL(h.url()).searchParams.get('room');
    await h.getByRole('button',{name:'复制邀请链接'}).click();
    assert.equal(await h.evaluate(()=>window.__copiedInvite),'https://t.me/FixtureBot?startapp=games_10023456_'+invite);
    await h.evaluate(()=>{window.Telegram.WebApp.openTelegramLink=v=>{window.__shareInvite=v}});
    await h.getByRole('button',{name:'分享到群'}).click();
    const chooser=new URL(await h.evaluate(()=>window.__shareInvite));
    assert.equal(chooser.origin,'https://t.me');assert.equal(chooser.pathname,'/share/url');
    assert.equal(chooser.searchParams.get('url'),'https://t.me/FixtureBot?startapp=games_10023456_'+invite);
    const direct=await prepareClient(2,null,null,false,{sdkBlocked:true,rawInit:signed(2,'games_10023456_'+invite)});
    await direct.getByText('等待玩家',{exact:true}).waitFor({timeout:10000});
    assert.equal(new URL(direct.url()).searchParams.get('room'),invite);
    await direct.getByRole('button',{name:'离开房间'}).click();
    await direct.getByRole('heading',{name:'斗地主',exact:true}).waitFor();
    await direct.close();
    await h.getByRole('button',{name:'离开房间'}).click();await h.getByRole('heading',{name:'斗地主',exact:true}).waitFor();await h.close();
    console.log('Signed main app room link enters and seats the correct player.');
    let pages=await create('斗地主','-10023456',3);
    const [host,peer]=pages;
    await host.getByRole('button',{name:'叫3分'}).click();
    await host.getByRole('button',{name:'出牌',exact:true}).waitFor();
    assert.equal(await host.locator('#hand [data-card]').count(),20);
    await peer.getByText('地主已确定',{exact:false}).waitFor();
    assert.equal(await peer.locator('#hand [data-card]').count(),17);
    const cards=await host.locator('#hand [data-card]').evaluateAll(ns=>ns.map(n=>n.dataset.card));
    const opp=await peer.locator('#hand [data-card]').evaluateAll(ns=>ns.map(n=>n.dataset.card));
    assert.equal(cards.filter(c=>opp.includes(c)).length,0);
    if(process.env.SCREENSHOT_PREFIX)await host.screenshot({path:process.env.SCREENSHOT_PREFIX+'-landlord.png',fullPage:true});
    assert.equal(await host.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
    await host.locator('#hand [data-card]').first().click();
    await host.getByRole('button',{name:'出牌',exact:true}).click();
    await host.waitForFunction(()=>document.querySelectorAll('#hand [data-card]').length===19);
    for(const p of pages)await p.close();

    pages=await create('四川麻将','-10034567',4,true);
    const mahjong=pages[0];
    assert.equal(await mahjong.locator('#hand [data-card]').count(),13);
    assert.equal(await mahjong.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
    if(process.env.SCREENSHOT_PREFIX)await mahjong.screenshot({path:process.env.SCREENSHOT_PREFIX+'-mahjong.png',fullPage:true});
    const actions=await mahjong.locator('#actions button').allTextContents();
    assert(actions.some(v=>v.includes('万')));
    await mahjong.locator('#actions button').first().click();
    await pages[1].locator('#actions button').first().waitFor();
    for(const p of pages)await p.close();

    pages=await create('广东麻将','-10045678',4);
    assert.equal(await pages[0].locator('#hand [data-card]').count(),14);
    await pages[0].locator('#hand [data-card]').first().click();
    await pages[0].getByRole('button',{name:'打出选中的牌'}).click();
    await pages[0].waitForFunction(()=>document.querySelectorAll('#hand [data-card]').length===13);
    for(const p of pages)await p.close();

    pages=await create('掼蛋','-10056789',4);
    assert.equal(await pages[0].locator('#hand [data-card]').count(),27);
    await pages[0].locator('#hand [data-card]').first().click();
    await pages[0].getByRole('button',{name:'出牌',exact:true}).click();
    await pages[0].waitForFunction(()=>document.querySelectorAll('#hand [data-card]').length===26);
    for(const p of pages)await p.close();

    pages=await create('跑得快','-10067890',3);
    let first=null;
    for(const p of pages) {
      await p.locator('#hand [data-card]').first().waitFor();
      assert.equal(await p.locator('#hand [data-card]').count(),16);
      if(await p.locator('#hand [data-card="0:3:S"]').count())first=p;
    }
    assert(first);
    await first.locator('#hand [data-card="0:3:S"]').click();
    await first.getByRole('button',{name:'出牌',exact:true}).click();
    await first.waitForFunction(()=>document.querySelectorAll('#hand [data-card]').length===15);
    for(const p of pages)await p.close();

    pages=await create('升级（拖拉机）','-10078901',4,true);
    for(const p of pages) {
      await p.locator('#hand [data-card]').first().waitFor();
      assert.equal(await p.locator('#hand [data-card]').count(),25);
    }
    await pages[0].getByRole('button',{name:'过',exact:true}).click();
    await pages[1].getByRole('button',{name:'过',exact:true}).waitFor();
    assert.deepEqual(errors,[]);
    console.log('Real HTTP + browser multiplayer flow passed for all six games: signed identities, rooms, private hands, bid/play, Mahjong turn, mobile/desktop layout.');
  } finally {
    if(browser)await browser.close();
    server.kill();
  }
})().catch(e=>{console.error(e);process.exitCode=1});
