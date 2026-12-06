"use strict";
// System diagnosis: measured over 7 days on the main, refreshed every 5 minutes or on demand.
let diagnosisLoadedAt=0;
const severityNames={critical:"Kritike",high:"E lartë",medium:"Mesatare",low:"E ulët"};
async function loadDiagnosis(force=false){
  if($("studio").hidden||(!force&&Date.now()-diagnosisLoadedAt<300000))return;
  diagnosisLoadedAt=Date.now();
  try{renderDiagnosis(await api("/api/diagnosis"));}
  catch(error){diagnosisLoadedAt=0;$("diagnosis-findings").innerHTML=`<li class="muted">${esc(error.message)}</li>`;}
}
function renderDiagnosis(d){
  const score=$("diagnosis-score");
  score.textContent=`Shëndeti ${d.score}/100`;
  score.className="diagnosis-score "+(d.score>=75?"good":d.score>=40?"warn":"bad");
  const widest=Math.max(1,...d.chain.map(stage=>stage.per_day||0));
  $("diagnosis-chain").innerHTML=d.chain.map(stage=>{
    const limit=stage.key===d.bottleneck, value=stage.per_day===null?"—":Math.round(stage.per_day);
    return `<article class="${limit?"limit":""}"><small>${esc(stage.label)}${limit?" · PENGESA":""}</small><strong>${value}</strong><span>klipe gati / ditë</span><div class="diagnosis-bar"><i style="width:${Math.max(2,(stage.per_day||0)/widest*100)}%"></i></div><p>${esc(stage.detail)}</p></article>`;
  }).join('<b class="diagnosis-arrow" aria-hidden="true">→</b>');
  $("diagnosis-findings").innerHTML=d.findings.map(item=>`<li class="${item.severity}"><div class="diagnosis-head"><span class="badge">${severityNames[item.severity]}</span><span class="diagnosis-owner">${item.owner==="code"?"Rregullohet në kod":"E rregullon ti"}</span></div><strong>${esc(item.title)}</strong><ul>${item.evidence.map(line=>`<li>${esc(line)}</li>`).join("")}</ul><p>Si rregullohet:</p><ol>${item.fixes.map(line=>`<li>${esc(line)}</li>`).join("")}</ol></li>`).join("")||'<li class="good"><strong>Asnjë pengesë e matur në 7 ditët e fundit.</strong></li>';
  const bySeverity=Object.keys(severityNames).map(key=>[key,d.findings.filter(item=>item.severity===key).length]).filter(([,n])=>n);
  $("diagnosis-findings-summary").textContent=d.findings.length?`${d.findings.length} pengesa · `+bySeverity.map(([key,n])=>`${n} ${severityNames[key].toLowerCase()}`).join(" · ")+" — hap për hapat e rregullimit":"Asnjë pengesë e matur";
  $("diagnosis-time").textContent="Matur "+ago(d.generated_at);
}
$("diagnosis-refresh").onclick=()=>loadDiagnosis(true);
setInterval(()=>{if(!document.hidden)loadDiagnosis();},15000);
loadDiagnosis();
