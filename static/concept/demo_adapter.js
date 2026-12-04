/* Concept build: the live desk's page, served the fictional DEMO_DATA instead of the local server.
   Answers the page's four API calls in the browser, so the file opens on its own (no server). */
(function(){
  const key = n => n.trim().toLowerCase().replace(/\s+/g, " ");
  function seeded(s){ let h=1779033703^s.length; for(let i=0;i<s.length;i++){ h=Math.imul(h^s.charCodeAt(i),3432918353); h=h<<13|h>>>19; }
    return ()=>{ h=Math.imul(h^h>>>16,2246822507); h=Math.imul(h^h>>>13,3266489909); return ((h^=h>>>16)>>>0)/4294967296; }; }
  const money = v => v>=1e9 ? "$"+(v/1e9).toFixed(1).replace(/\.0$/,"")+"B" : "$"+Math.round(v/1e6)+"M";
  const titleCase = n => n.trim().split(/\s+/).map(w=>w[0].toUpperCase()+w.slice(1)).join(" ");

  // A believable, fictional profile for a name typed into the profile builder (same name -> same profile).
  function makeProfile(name){
    const r=seeded(key(name)), pick=a=>a[Math.floor(r()*a.length)];
    const worth=Math.round(Math.pow(10, 7.3+r()*2.3)/1e6)*1e6;
    const cats=["contemporary","impmod","british","oldmasters","asian","latam","african","islamic","photos","design","americana","books","jewelry","watches","cars","wine","handbags","prints"];
    const keys=cats.sort(()=>r()-.5).slice(0,2+Math.floor(r()*3));
    const tags=keys.map(k=>[k,[pick(["met","cleveland","harvard","wikipedia","news"])],"Concept data: fictional finding"]);
    const rank=worth>=1e9 ? "#"+(100+Math.floor(r()*2400)).toLocaleString() : null;
    if(rank) tags.push(["wealth",`Forbes billionaire ${rank} (Aug 2026)`,["forbes"]]);
    if(r()>.5) tags.push(["aff","Museum donor (The Met)",["met"]]);
    const nm=name===name.toLowerCase()?titleCase(name):name.trim();
    return {name:nm, role:"Entered by hand", signal:"buy", pending:false,
      short_bio:`${nm} is a fictional person generated for the concept build. In the live desk this is the first two sentences of their Wikipedia article.`,
      bio_facts:[], wikipedia_url:null, worth, worthLabel: rank?`${money(worth)} · Forbes, 31 Aug 2026`:`${money(worth)} · Wikidata`, worthSource: rank?"forbes":"wikipedia",
      tags, credits:[],
      find:{wikipedia:["Concept data: fictional profile"], forbes:[rank?`On the Forbes list: ${rank}, ${money(worth)} (31 Aug 2026)`:"Not on the Forbes billionaires list"],
            sec:["No Form 4 insider sales on file"], met:["Concept data: fictional credit lines"], cleveland:["No credit lines naming them"],
            harvard:["No credit lines naming them"], news:["No stories pulled for this name"], rules:[`${tags.length} tags from keyword rules (no AI)`],
            social:["Concept data: no account on Wikidata"], claude:["Concept data: Claude research runs in the live desk when turned on"]}};
  }

  function live(){
    const now=Date.now();
    const day=new Date().getDate();
    return {demo:false, free_only:true, stats:{scanned_month: 1450 + day*96}, people:JSON.parse(JSON.stringify(DEMO_DATA.people)),
      stories:DEMO_DATA.stories.map(s=>{
        const pulled=new Date(now-s.pulledHoursAgo*3600e3); pulled.setMinutes(pulled.getMinutes()<30?0:30,0,0);
        return {...s, pulled:pulled.toISOString(), published:new Date(pulled.getTime()-s.publishedOffsetMin*60e3).toISOString()};
      })};
  }
  function status(){
    const last=new Date(); last.setMinutes(last.getMinutes()<30?0:30,0,0);
    return {demo:false, last_pull:{started_at:last.toISOString()}, next_pull_at:new Date(last.getTime()+30*60e3).toISOString(),
            requests_24h:48, request_limit:95};
  }
  // Replies arrive on a later task, after the page's own script has run, so the overrides below can apply first.
  const reply = (body, ok=true) => new Promise(res=>setTimeout(()=>{ applyOverrides(); res({ok, status:ok?200:400, json:async()=>body}); }, 0));

  const realFetch = window.fetch ? window.fetch.bind(window) : null;
  window.fetch = function(url, opts){
    const u=String(url);
    if(u.endsWith("/api/live")) return reply(live());
    if(u.endsWith("/api/status")) return reply(status());
    if(u.endsWith("/api/pull")) return reply({status:"ok", new:0});
    if(u.endsWith("/api/live/profile")){
      const name=((JSON.parse((opts&&opts.body)||"{}").name)||"").trim();
      if(!name) return reply({error:"Enter a name first."}, false);
      const id="p:"+key(name), hit=DEMO_DATA.people[id] || Object.entries(DEMO_DATA.people).find(([,p])=>key(p.name)===key(name));
      if(hit) return reply(Array.isArray(hit) ? {id:hit[0], person:{...hit[1], pending:false}} : {id, person:{...hit, pending:false}});
      return reply({id, person:makeProfile(name)});
    }
    return realFetch ? realFetch(url, opts) : Promise.reject(new Error("offline"));
  };

  // After the page's own script: label the build, hide live-only controls, and credit fictional bios honestly.
  let applied=false;
  function applyOverrides(){
    if(applied || typeof renderStatus!=="function") return; applied=true;
    const pill=document.getElementById("modePill"); if(pill) pill.textContent="Concept · dummy data";
    const pull=document.getElementById("pullNow"); if(pull) pull.style.display="none";
    if(typeof renderStatus==="function"){ const rs=renderStatus;
      renderStatus=function(){ rs(); const p=document.getElementById("modePill"); if(p) p.textContent="Concept · dummy data"; }; }
    if(typeof bioBlock==="function"){ const bb=bioBlock;
      bioBlock=function(p){ return bb(p).replace(/<p class="note" style="margin:8px 0 0">From <a[\s\S]*?<\/p>$/,
        `<p class="note" style="margin:8px 0 0">Fictional bio for the concept build. In the live desk it comes from Wikipedia (CC BY-SA 4.0) and Wikidata.</p>`); }; }
  }
  window.addEventListener("DOMContentLoaded", applyOverrides);
})();
