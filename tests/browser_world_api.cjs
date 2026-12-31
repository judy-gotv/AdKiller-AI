/* Actual HTTP + all eight world renderers; synthetic signed Telegram identities. */
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const crypto=require('node:crypto');
const {chromium}=require('playwright');
const path=require('node:path');
const root=path.resolve(__dirname,'..');
const token='12345:synthetic';
const CID='-10023456',OTHER='-10034567';
function signed(uid,startParam) {
  const fields={auth_date:String(Math.floor(Date.now()/1000)),query_id:'world-fixture-'+uid,user:JSON.stringify({id:uid,first_name:'Synthetic'+uid})};
  if(startParam)fields.start_param=startParam;
  const check=Object.keys(fields).sort().map(k=>k+'='+fields[k]).join('\n');
  fields.hash=crypto.createHmac('sha256',crypto.createHmac('sha256','WebAppData').update(token).digest()).update(check).digest('hex');
  return new URLSearchParams(fields).toString();
}
(async()=>{
  const server=spawn(process.env.PYTHON||'python',['tests/game_web_fixture.py'],{cwd:root,env:process.env,stdio:['ignore','pipe','pipe']});let err='',browser;
  server.stderr.on('data',d=>err+=d.toString());
  try {
    const port=await new Promise((resolve,reject)=>{
      const timeout=setTimeout(()=>reject(Error('Fixture startup timeout: '+err)),15000);let buf='';
      server.stdout.on('data',d=>{buf+=d;if(buf.includes('\n')){clearTimeout(timeout);try{resolve(JSON.parse(buf.split('\n')[0]).port)}catch(e){reject(e)}}});
      server.once('exit',c=>{clearTimeout(timeout);reject(Error('Fixture exit '+c+': '+err))});
    });
    browser=await chromium.launch({executablePath:process.env.CHROMIUM||undefined,headless:true,args:['--no-sandbox']});
    const errors=[];
    async function client(uid,cid,desktop=false,directKind=null,privateInvite=null){
      const p=await browser.newPage({viewport:desktop?{width:1100,height:900}:{width:390,height:844}});
      const record={last:null,action:null};p.on('pageerror',e=>errors.push(e.message));
      // No SDK network dependency; launch data in genuine signed test fragment.
      await p.route('https://telegram.org/js/telegram-web-app.js',()=>{});
      await p.route('https://game.example/**',async r=>{
        const rq=r.request(),u=new URL(rq.url());
        const resp=await fetch('http://127.0.0.1:'+port+u.pathname+u.search,{method:rq.method(),headers:rq.method()==='POST'?{'Content-Type':'application/json','X-Telegram-Init-Data':rq.headers()['x-telegram-init-data'],'Origin':'https://game.example'}:{},...(rq.method()==='POST'?{body:rq.postData()}:{} )});
        const bytes=Buffer.from(await resp.arrayBuffer()),headers={};
        for(const [k,v] of resp.headers.entries())if(!['content-length','transfer-encoding','connection','content-encoding'].includes(k))headers[k]=v;
        if(rq.method()==='POST'){
          record.last=JSON.parse(bytes.toString());
          if(rq.postDataJSON().op==='world_action')record.action=record.last;
        }
        await r.fulfill({status:resp.status,headers,body:bytes});
      });
      await p.addInitScript(()=>{Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async value=>{window.__copiedInvite=value}}});});
      await p.goto('https://game.example/games/'+(directKind?'':'worlds/?chat='+cid+'&ui=8'+(privateInvite||''))+'#'+new URLSearchParams({tgWebAppData:signed(uid,directKind?'worlds_'+cid.slice(1)+'_'+directKind:undefined),tgWebAppPlatform:'tdesktop'}),{waitUntil:'commit'});
      if(directKind){
        await p.locator(`.${directKind.split("_")[0]}-world`).waitFor({timeout:12000});
        assert.equal(record.last.kind,directKind.split("_")[0]);return {p,record};
      }
      await p.locator('[data-world-kind="farm"]').waitFor({timeout:12000});
      assert.equal(await p.locator('#world-list button[data-world-kind]').count(),8);
      const open=async kind=>{await p.locator(`[data-world-kind="${kind}"]`).click();await p.locator(`.${kind}-world`).waitFor();await p.locator('#world-content[aria-busy="false"]').waitFor();assert.equal(record.last.kind,kind);return record.last.state;};
      const act=async locator=>{record.action=null;await locator.click();await p.waitForFunction(()=>document.querySelector('#world-content')?.getAttribute('aria-busy')==='false');for(let i=0;!record.action&&i<50;i++)await new Promise(r=>setTimeout(r,50));assert.equal(record.action?.ok,true,JSON.stringify(record.action));return record.action.state;};
      const back=async()=>{await p.locator('#world-back').click();await p.locator('[data-world-kind="farm"]').waitFor();};
      const snap=async kind=>{assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);if(process.env.SCREENSHOT_PREFIX)await p.screenshot({path:process.env.SCREENSHOT_PREFIX+'-'+kind+'.png',fullPage:true});};
      return {p,record,open,act,back,snap};
    }
    for(const kind of ['farm','beast','chess','planet','island','friendfarm','parking','charging']){
      const linked=await client(3,CID,false,kind);await linked.p.close();
    }
    console.log('All eight signed direct world links open the intended visual world.');
    const a=await client(1,CID);const b=await client(2,OTHER,true);
    if(process.env.SCREENSHOT_PREFIX)await a.p.screenshot({path:process.env.SCREENSHOT_PREFIX+'-lobby.png',fullPage:true});
    await a.open('farm');let s=await a.act(a.p.getByRole('button',{name:'加入农场队'}));assert.equal(s.role,'farm');
    s=await a.act(a.p.getByRole('button',{name:'田地 1 种植胡萝卜'}));assert.equal(s.own.plots[0].crop,'carrot');
    await b.open('farm');s=await b.act(b.p.getByRole('button',{name:'加入餐厅队'}));assert.equal(s.role,'restaurant');assert.equal(s.shared.teams.farm,1);await a.snap('farm');
    await a.back();await b.back();
    const beast=await a.open('beast');s=await a.act(a.p.getByRole('button',{name:'登上迎战队列'}));assert(s.self.your_turn);
    s=await a.act(a.p.getByRole('button',{name:/贴春联/}));assert(s.hp<beast.hp && s.ward>0);
    const other=await b.open('beast');assert.equal(other.hp,s.hp);await a.snap('beast');
    await a.back();await b.back();
    s=await a.open('chess');const board=s.boards[0],city=s.cities.find(c=>c.id===board.red).label;
    await a.p.getByRole('button',{name:city,exact:true}).click();s=await a.act(a.p.getByRole('button',{name:'确认代表 '+city}));
    const match=s.boards.find(b=>b.red===s.city);assert(match.can_vote&&match.legal.length>0);
    const move=match.legal[0];await a.p.locator(`[data-square="${move[0]}"]`).click();await a.p.locator(`[data-square="${move[1]}"]`).click();
    s=await a.act(a.p.getByRole('button',{name:'确认投票'}));assert.deepEqual(s.boards.find(b=>b.id===match.id).my_vote,move);assert.equal(s.boards.find(b=>b.id===match.id).total,1);
    const witness=await b.open('chess');assert.equal(witness.boards.find(b=>b.id===match.id).total,1);await a.snap('chess');
    await a.back();await b.back();
    const planet=await a.open('planet');await a.p.locator('.pw-tile').first().click();s=await a.act(a.p.getByRole('button',{name:/探索（/}));assert(s.self.balance>planet.self.balance);
    s=await a.act(a.p.getByRole('button',{name:'建设 +1',exact:true}));const sector=s.regions[0];assert.equal(sector.progress,1);
    const p2=await b.open('planet');assert.equal(p2.regions[0].progress,1);await a.snap('planet');
    await a.back();await b.back();
    await a.open('island');s=await a.act(a.p.getByRole('button',{name:'加入 晨辉盟'}));assert.equal(s.own.faction,'sun');
    const old=s.own.inventory.grain;s=await a.act(a.p.getByRole('button',{name:/采集 风粮/}));assert(s.own.inventory.grain>old);await a.snap('island');
    await a.back();
    await a.open('friendfarm');s=await a.act(a.p.getByRole('button',{name:'创建我的农场'}));assert.equal(s.own.plots.length,6);
    s=await a.act(a.p.getByRole('button',{name:'种白菜'}).first());assert.equal(s.own.plots[0].crop,'cabbage');
    const code=s.own.invite;
    await b.open('friendfarm');await b.act(b.p.getByRole('button',{name:'创建我的农场'}));
    await b.p.locator('input[placeholder="好友可见昵称（可留空）"]').fill("田园好友");
    s=await b.act(b.p.getByRole('button',{name:'保存昵称'}));assert.equal(s.own.nickname,"田园好友");
    await b.p.locator('input[placeholder="好友邀请码"]').fill(code);
    s=await b.act(b.p.locator('input[placeholder="好友邀请码"]+button'));assert(s.own);
    await a.p.locator('#world-refresh').click();await a.p.getByRole('button',{name:/接受 农友/}).waitFor();
    s=await a.act(a.p.getByRole('button',{name:/接受 农友/}));assert.equal(s.friends.length,1);assert.equal(s.friends[0].nickname,"田园好友");
    await b.p.locator('#world-refresh').click();await b.p.getByRole('button',{name:'访问',exact:true}).waitFor();
    s=await b.act(b.p.getByRole('button',{name:'访问',exact:true}));assert(s.visit.plots[0].crop==='cabbage');
    assert.equal(await b.p.locator('.ff-layout').evaluate(x=>getComputedStyle(x).display),'grid');
    assert.equal(await b.p.locator('.ff-field-panel .ff-plots .ff-plot').count(),6);
    await b.snap('friendfarm-desktop-visit');
    s=await b.act(b.p.getByRole('button',{name:'帮施肥',exact:true}));assert.equal(s.visit.plots[0].fert,1);
    s=await b.act(b.p.getByRole('button',{name:'← 回到我的农场'}));assert.equal(s.visit,null);
    assert.equal(await b.p.locator('.ff-seed.selected').count(),1);
    await b.snap('friendfarm-desktop');
    await a.p.locator('#world-refresh').click();await a.p.getByText(/浇水.*虫害.*已偷/).first().waitFor();
    assert.equal(await a.p.getByRole('navigation',{name:'农场快捷导航'}).getByRole('button').count()>=7,true);
    assert.equal(await a.p.locator('progress.ff-grow').count()>=1,true);
    await a.snap('friendfarm-mobile-top');
    await a.p.getByRole('navigation',{name:'农场快捷导航'}).getByRole('button',{name:'🤝 好友'}).click();
    await a.p.waitForFunction(()=>{const e=[...document.querySelectorAll('.ff-panel h3')].find(x=>x.textContent.includes('好友与脚印'));if(!e)return false;const r=e.getBoundingClientRect();return r.top>=0&&r.top<innerHeight;});
    await a.snap('friendfarm');
    await a.back();await b.back();
    await a.open("parking");s=await a.act(a.p.getByRole("button",{name:"创建我的车库"}));assert.equal(s.own.slots.length,3);
    const pkcode=s.own.code;
    await b.open("parking");await b.act(b.p.getByRole("button",{name:"创建我的车库"}));
    await b.p.getByRole("textbox",{name:"对方停车邀请码"}).fill(pkcode);
    await b.act(b.p.getByRole("button",{name:"发送好友申请"}));
    await a.p.locator("#world-refresh").click();await a.p.getByRole("button",{name:/接受 车友/}).waitFor();
    s=await a.act(a.p.getByRole("button",{name:/接受 车友/}));assert.equal(s.friends.length,1);
    await b.p.locator("#world-refresh").click();await b.p.getByRole("button",{name:/访问 车友/}).waitFor();
    s=await b.act(b.p.getByRole("button",{name:/访问 车友/}));assert.equal(s.visit.slots.length,3);
    s=await b.act(b.p.getByRole("button",{name:"停车到 1 号位"}));assert.equal(s.own.parking.slot,0);
    await b.snap("parking-visit");
    await a.p.locator("#world-refresh").click();await a.p.getByRole("button",{name:/贴条罚款/}).waitFor();
    await a.snap("parking");
    s=await a.act(a.p.getByRole("button",{name:/贴条罚款/}));assert.equal(s.own.slots[0].occupied,false);
    await a.back();await b.back();
    await a.open("charging");s=await a.act(a.p.getByRole("button",{name:"创建我的充电站"}));assert.equal(s.own.slots.length,3);assert.equal(s.cars[0].name,"老头乐");
    const chcode=s.own.code;assert.notEqual(chcode,pkcode);assert.equal(s.friends.length,0);
    await b.open("charging");await b.act(b.p.getByRole("button",{name:"创建我的充电站"}));
    await b.p.getByRole("textbox",{name:"对方充电邀请码"}).fill(chcode);
    await b.act(b.p.getByRole("button",{name:"发送好友申请"}));
    await a.p.locator("#world-refresh").click();await a.p.getByRole("button",{name:/接受 车友/}).waitFor();
    s=await a.act(a.p.getByRole("button",{name:/接受 车友/}));assert.equal(s.friends.length,1);
    await b.p.locator("#world-refresh").click();await b.p.getByRole("button",{name:/访问 车友/}).waitFor();
    s=await b.act(b.p.getByRole("button",{name:/访问 车友/}));assert.equal(s.visit.slots.length,3);
    s=await b.act(b.p.getByRole("button",{name:"充电到 1 号桩"}));assert.equal(s.own.parking.slot,0);assert.equal(s.max_seconds,21600);
    await b.snap("charging-visit");
    await a.p.locator("#world-refresh").click();await a.p.getByRole("button",{name:/拔枪罚款/}).waitFor();
    await a.snap("charging");
    s=await a.act(a.p.getByRole("button",{name:/拔枪罚款/}));assert.equal(s.own.slots[0].occupied,false);
    // Real copy buttons use server-generated links, not the raw code or auth data.
    for(const kind of ["friendfarm","parking","charging"]){
      await a.back();await a.open(kind);
      const link=a.record.last.friend_invite_url;
      await a.p.getByRole("button",{name:"复制好友邀请链接",exact:true}).click();
      assert.equal(await a.p.evaluate(()=>window.__copiedInvite),link);
      const payload=new URL(link).searchParams.get("startapp");
      assert.match(payload,new RegExp("^worlds_"+CID.slice(1)+"_"+kind+"_f_[0-9a-f]{16}$"));
      const invite=await client(3,CID,false,payload.split("_").slice(2).join("_"));
      await invite.p.getByText("收到好友邀请",{exact:false}).waitFor();
      assert.equal(invite.record.last.state.own,null);
      const joinLabel={friendfarm:"创建我的农场",parking:"创建我的车库",charging:"创建我的充电站"}[kind];
      await invite.p.getByRole("button",{name:joinLabel}).click();
      await invite.p.getByRole("button",{name:"确认发送好友申请"}).waitFor();
      assert.equal(invite.record.last.state.requests.length,0);
      assert.equal(invite.record.last.state.outgoing.length,0);
      await invite.p.getByRole("button",{name:"确认发送好友申请"}).click();
      await invite.p.getByText("好友申请已保存",{exact:false}).waitFor();
      assert.equal(invite.record.last.state.friends.length,0);
      assert.equal(invite.record.last.state.outgoing.length,1);
      await invite.p.close();
      await a.p.locator("#world-refresh").click();
      await a.p.getByRole("button",{name:/接受 /}).waitFor();
      await a.act(a.p.getByRole("button",{name:/接受 /}));
    }
    await a.back();await a.open("friendfarm");
    await a.act(a.p.getByRole("button",{name:"创建公会"}));
    await a.p.getByRole("button",{name:"复制公会邀请链接"}).click();
    const link=await a.p.evaluate(()=>window.__copiedInvite);
    assert.equal(link,a.record.last.guild_invite_url);
    const invite=await client(3,CID,false,new URL(link).searchParams.get("startapp").split("_").slice(2).join("_"));
    await invite.p.getByRole("button",{name:"确认加入公会"}).click();
    await invite.p.getByText("操作成功",{exact:false}).waitFor();
    assert.equal(invite.record.last.state.guild.members,2);
    await invite.p.close();
    assert.deepEqual(errors,[]);
    console.log('Eight visible world games: real signed HTTP, new Mini App without SDK, cross-group farm/beast/chess/planet/friendfarm, valid plot/raid/vote/terraform/island, nickname and mutual farm help actions, independent real parking and charging invitations and owner tickets, no page errors/mobile overflow.');
  } finally {if(browser)await browser.close();server.kill();}
})().catch(e=>{console.error(e);process.exitCode=1});
