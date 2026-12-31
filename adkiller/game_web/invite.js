/* Only server-issued Telegram links are shared. Never send launch auth data. */
(() => {
  "use strict";
  function valid(url) {
    return typeof url==="string" && /^https:\/\/t\.me\/[A-Za-z0-9_]{5,32}\?start(?:app)?=[A-Za-z0-9_-]{1,64}$/.test(url);
  }
  function manual(text) {
    // Works in Telegram clients where Clipboard API is disabled.
    const box=document.createElement("dialog");box.style.cssText="max-width:90vw;width:380px;padding:16px;border-radius:12px;box-sizing:border-box";
    const label=document.createElement("p");label.textContent="长按或选中链接，手动复制";
    const field=document.createElement("textarea");field.readOnly=true;field.value=text;field.rows=4;field.style.cssText="width:100%;box-sizing:border-box;word-break:break-all";
    const close=document.createElement("button");close.textContent="关闭";close.onclick=()=>typeof box.close==="function"?box.close():box.remove();box.append(label,field,close);document.body.append(box);
    box.addEventListener("close",()=>box.remove(),{once:true});
    if(typeof box.showModal==="function")box.showModal();else box.setAttribute("open","");
    field.focus();field.select();
  }
  async function copy(text,report=()=>{}) {
    if(!text)return;
    try {await navigator.clipboard.writeText(text);report("已复制，可粘贴到群里");return;}catch(_){}
    const field=document.createElement("textarea");field.value=text;field.readOnly=true;field.style.cssText="position:fixed;left:0;top:0;opacity:0";document.body.append(field);field.select();
    let ok=false;try{ok=document.execCommand("copy")}catch(_){}finally{field.remove()}
    if(ok)report("已复制，可粘贴到群里");else manual(text);
  }
  function share(url,title) {
    if(!valid(url))return;
    const link="https://t.me/share/url?"+new URLSearchParams({url,text:title});
    try {if(typeof window.Telegram?.WebApp?.openTelegramLink==="function"){window.Telegram.WebApp.openTelegramLink(link);return;}}catch(_){}
    // No automatic posting: Telegram's share chooser is user-controlled.
    const a=document.createElement("a");a.href=link;a.target="_blank";a.rel="noopener noreferrer";a.click();
  }
  function buttons(parent,url,title,cls,report,copyLabel="复制邀请链接",shareLabel="分享到群") {
    if(!valid(url))return;
    for(const [label,fn] of [[copyLabel,()=>copy(url,report)],[shareLabel,()=>share(url,title)]]) {
      const b=document.createElement("button");b.type="button";b.className=cls;b.textContent=label;b.onclick=label===copyLabel?()=>copy(url,m=>{b.textContent="✓ 已复制";report(m);setTimeout(()=>{b.textContent=label},2500)}):fn;parent.append(b);
    }
  }
  window.AdkillerInvite={valid,copy,share,buttons};
})();
