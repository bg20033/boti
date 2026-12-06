"use strict";
// Compact dashboard statistics: KPI strip, 24h hourly output, stage speed and per-channel yield.
const stageSpeedOrder=["transcribe","analyze","render","quality","repair"];
function since(timestamp){const minutes=Math.max(0,(Date.now()/1000-timestamp)/60);return minutes<1?"tani":minutes<60?`${Math.floor(minutes)} min`:minutes<2880?`${Math.floor(minutes/60)} orë`:`${Math.floor(minutes/1440)} ditë`;}
function number(value){return value===null||value===undefined?"—":Number(value).toLocaleString("de-DE");}
function renderDashboardStats(s){
  const st=s.stats, count=s.counts||{};
  const library=Object.values(count).reduce((sum,value)=>sum+value,0);
  if(!st){
    $("stats").innerHTML=[[library,"Momente të gjetura","Në bibliotekë"],[count.ready||0,"Klipe gati","Kaluan cilësinë"]].map(tile).join("");
    return;
  }
  const jobs=st.jobs||{};
  $("stats").innerHTML=[
    [st.ready_1h,"Gati · ora e fundit",`≈ ${number(st.pace_24h_from_last_hour)} / 24h me këtë ritëm`,"accent"],
    [st.ready_24h,"Gati · 24 orë",`${number(st.ready_minutes_24h)} min video`],
    [st.ready_7d,"Gati · 7 ditë",`${number(count.ready||0)} në bibliotekë`],
    [st.pass_percent_24h===null?"—":st.pass_percent_24h+"%","Kalojnë cilësinë",`${number(st.decided_24h)} vendime /24h`],
    [jobs.processing||0,"VOD në përpunim",`${number(jobs.waiting)} në radhë · ${number(jobs.finished)} mbaruan /24h`],
    [st.vod_hours_transcribed_24h,"Orë VOD të dëgjuara","Transkriptuar /24h"],
    [st.average_clip_seconds===null?"—":Math.round(st.average_clip_seconds)+"s","Gjatësia e klipit","Mesatarja /24h"],
    [s.disk.free_gb+" GB","Disk i lirë",s.disk.paused?"Shkarkimet në pritje":`Pragu ${s.settings.min_free_gb} GB`,s.disk.paused?"warn":""],
  ].map(tile).join("");
  renderHourly(st.hourly||[]);
  $("stage-speed").innerHTML=stageSpeedOrder.filter(kind=>st.tasks_24h?.[kind]).map(kind=>{const row=st.tasks_24h[kind];return `<span><b>${esc(status(kind))}</b>${number(row.completed)} · ${esc(elapsed(row.average_seconds))}</span>`;}).join("")+(st.failed_tasks_24h?`<span class="bad"><b>Dështuan</b>${number(st.failed_tasks_24h)}</span>`:"");
  renderChannelStats(st.channels||[],s);
}
function tile([value,label,note,tone]){return `<div class="stat ${tone||""}"><span>${esc(label)}</span><strong>${typeof value==="number"?number(value):esc(String(value))}</strong><small>${esc(note)}</small></div>`;}
function renderHourly(rows){
  const peak=Math.max(1,...rows.map(row=>row.ready+row.rejected));
  $("hourly-chart").innerHTML=rows.map(row=>{
    const label=row.hours_ago===0?"ora e fundit":`${row.hours_ago}–${row.hours_ago+1} orë më parë`;
    return `<div class="hour" title="${esc(label)}: ${row.ready} gati, ${row.rejected} refuzuar"><i class="rejected" style="height:${row.rejected/peak*100}%"></i><i class="ready" style="height:${row.ready/peak*100}%"></i></div>`;
  }).join("");
  const ready=rows.reduce((n,row)=>n+row.ready,0), best=rows.reduce((top,row)=>row.ready>top.ready?row:top,{ready:0,hours_ago:0});
  $("hourly-summary").textContent=ready?`Maksimumi ${best.ready} klipe në një orë · ${best.hours_ago===0?"ora e fundit":best.hours_ago+" orë më parë"}`:"Ende pa klipe të kontrolluara në 24 orët e fundit";
}
function renderChannelStats(channels,s){
  const enabled=channels.filter(row=>row.enabled);
  $("channel-stats-summary").textContent=`${enabled.length} kanale aktive · ${number(channels.reduce((n,row)=>n+row.pending,0))} VOD në pritje · ${number(channels.reduce((n,row)=>n+row.active,0))} në punë`;
  $("channel-stats").innerHTML=channels.map(row=>{
    const state=!row.enabled?'<span class="badge">Fikur</span>':row.error?`<span class="badge error" title="${esc(row.error)}">Gabim</span>`:row.active?'<span class="badge busy">Në punë</span>':row.pending?'<span class="badge warn">Në radhë</span>':'<span class="badge good">Gati</span>';
    return `<tr><td><a href="https://kick.com/${encodeURIComponent(row.channel)}" target="_blank" rel="noopener noreferrer">${esc(row.channel)}</a></td><td>${state}</td><td class="num"><b>${number(row.ready_24h)}</b></td><td class="num">${number(row.ready_total)}</td><td class="num">${row.pass_percent===null?"—":row.pass_percent+"%"}</td><td class="num">${number(row.active)} / ${number(row.pending)}</td><td>${row.latest_vod?esc(since(row.latest_vod)):"—"}</td><td>${row.checked_at?esc(since(row.checked_at)):"—"}</td><td><button class="text-button" data-feed-check="${esc(row.id)}">Kontrollo</button></td></tr>`;
  }).join("")||'<tr><td colspan="9" class="empty">Shto kanale Kick te Cilësimet → Kanalet automatike.</td></tr>';
}
document.addEventListener("click",async event=>{
  const button=event.target.closest("[data-feed-check]");
  if(!button)return;
  button.disabled=true;
  try{await api(`/api/feeds/${button.dataset.feedCheck}/check`,{method:"POST"});notify("Kanali do të kontrollohet për VOD të reja brenda pak sekondash.");}
  catch(error){notify(error.message,true);}
  finally{button.disabled=false;}
});
