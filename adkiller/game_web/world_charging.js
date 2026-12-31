/* Independent charging world uses the audited shared view component. */
(() => {
  "use strict";
  window.AdkillerWorlds.charging=(root,state,send)=>{
    if(state.mode!=="charging")throw new Error("无效充电世界");
    window.AdkillerWorlds.parking(root,state,send);
  };
})();
