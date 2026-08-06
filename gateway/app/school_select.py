"""The /select-school step.

Replaces the vendor client's ``/select-language``. Their app asked which
language you wanted the interface in; ours asks **which school you attend**,
because that is the question that turns a generic course into *your* homework.

The screen is served from the gateway rather than built into the client bundle
so the provider list is data, not markup: a new school system is a registry
entry in ``PROVIDERS`` plus a service URL, and this file does not change.

Each provider is a separate docker service:
  populiweb -> gamify-populi (a standalone Apostles fork, :8160)
  nyu       -> the PAC student-life platform (:8091)
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)

PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "populiweb",
        "label": "PopuliWeb",
        "blurb": "Colleges and seminaries running Populi",
        "service": settings.populi_service_url,
        "health_path": "/api/lms/health",
        "connect_path": "/api/lms/populi/connect",
        "accent": "#6C3BF4",
    },
    {
        "id": "nyu",
        "label": "NYU",
        "blurb": "The NYU core curriculum",
        "service": settings.nyu_service_url,
        "health_path": "/health",
        "connect_path": None,          # not wired yet; the UI says so plainly
        "accent": "#57068C",           # NYU violet
    },
]


async def provider_status() -> list[dict[str, Any]]:
    """Probe each service so the picker reports what is actually reachable.

    A provider that is down is shown as down. Guessing "live" from a registry
    entry is how a picker ends up offering a school that cannot be connected.
    """
    out = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=2.0)) as c:
        for p in PROVIDERS:
            entry = {k: p[k] for k in ("id", "label", "blurb", "accent")}
            entry["connectable"] = bool(p["connect_path"])
            try:
                r = await c.get(p["service"] + p["health_path"])
                entry["reachable"] = r.status_code == 200
            except Exception:
                entry["reachable"] = False
            entry["state"] = (
                "live" if entry["reachable"] and entry["connectable"]
                else "coming-soon" if entry["reachable"]
                else "offline"
            )
            out.append(entry)
    return out


def find(provider_id: str) -> dict[str, Any] | None:
    return next((p for p in PROVIDERS if p["id"] == provider_id), None)


PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Choose your school</title>
<style>
  :root{--ink:#2b1a5e;--violet:#6C3BF4;--violet-2:#8A5CF6;--paper:#fdfbff;--line:#e6dcfb;--muted:#6f6390}
  *{box-sizing:border-box;margin:0;padding:0}
  body{min-height:100dvh;font-family:"Fira Sans Condensed",Montserrat,system-ui,-apple-system,sans-serif;
    color:var(--ink);background:radial-gradient(120% 80% at 50% -10%,#efe6ff,#e4dbfb 45%,#dcd2f7);
    display:flex;align-items:center;justify-content:center;padding:24px}
  .card{width:min(460px,100%);background:var(--paper);border-radius:24px;padding:30px 26px 26px;
    box-shadow:0 18px 50px rgba(48,20,110,.22);border:3px solid #d9caf8}
  .kicker{font-size:11px;font-weight:800;letter-spacing:.2em;text-transform:uppercase;color:var(--violet);text-align:center}
  h1{font-size:27px;font-weight:800;text-align:center;margin:10px 0 4px;line-height:1.12}
  .sub{text-align:center;color:var(--muted);font-size:14.5px;margin-bottom:22px}
  label{display:block;font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 7px}
  select,input{width:100%;padding:13px 14px;border:2px solid var(--line);border-radius:13px;
    font:inherit;font-size:15.5px;color:var(--ink);background:#fff;outline:none}
  select:focus,input:focus{border-color:var(--violet)}
  .row{margin-bottom:15px}
  .state{display:inline-flex;align-items:center;gap:6px;font-size:11.5px;font-weight:700;
    padding:3px 9px;border-radius:999px;margin-left:8px;vertical-align:middle}
  .live{background:#e4f8ec;color:#12694a}.soon{background:#fff3dc;color:#8a5a10}.off{background:#fdeaea;color:#94282d}
  button{width:100%;padding:15px;border:0;border-radius:14px;font:inherit;font-size:16px;font-weight:800;
    color:#fff;background:linear-gradient(180deg,var(--violet-2),var(--violet));cursor:pointer;
    box-shadow:0 6px 0 #4b23bb;transition:transform .06s,box-shadow .06s}
  button:active{transform:translateY(4px);box-shadow:0 2px 0 #4b23bb}
  button[disabled]{background:#c9bfe4;box-shadow:0 6px 0 #a99ccd;cursor:not-allowed}
  .note{margin-top:14px;font-size:12.5px;color:var(--muted);text-align:center;line-height:1.45;min-height:34px}
  .note b{color:var(--ink)}
  .err{color:#94282d}
  fieldset{border:0}
</style></head>
<body>
<main class="card">
  <div class="kicker">Gamify your homework</div>
  <h1>Which school are you at?</h1>
  <p class="sub">Connect your campus and your real coursework becomes the game.</p>

  <form id="f">
    <div class="row">
      <label for="provider">School system</label>
      <select id="provider"><option>Loading…</option></select>
    </div>
    <fieldset id="populi-fields" hidden>
      <div class="row"><label for="school">School code</label>
        <input id="school" placeholder="e.g. gme" autocomplete="off" required></div>
      <div class="row"><label for="username">Username</label>
        <input id="username" autocomplete="username" required></div>
      <div class="row"><label for="password">Password</label>
        <input id="password" type="password" autocomplete="current-password" required></div>
    </fieldset>
    <button id="go" type="submit" disabled>Connect my school</button>
    <p class="note" id="note"></p>
  </form>
</main>
<script>
const $=id=>document.getElementById(id);
function explain(d,status){
  if(!d) return 'Connect failed ('+status+')';
  const x=d.detail!==undefined?d.detail:d.error;
  if(typeof x==='string') return x;
  if(Array.isArray(x)){                       // 422: array of pydantic errors
    return x.map(e=>{
      const field=Array.isArray(e.loc)?e.loc[e.loc.length-1]:'';
      return (field?field+': ':'')+(e.msg||'invalid');
    }).join('; ');
  }
  if(x&&typeof x==='object') return x.msg||JSON.stringify(x);
  return 'Connect failed ('+status+')';
}
let providers=[];

function paint(){
  const p=providers.find(x=>x.id===$('provider').value);
  const isPopuli=p&&p.id==='populiweb';
  $('populi-fields').hidden=!isPopuli||p.state!=='live';
  $('go').disabled=!p||p.state!=='live';
  $('note').className='note';
  $('note').innerHTML=
      !p?'':
      p.state==='live'?'Your credentials go to <b>'+p.label+'</b> for one sign-in. They are never stored.':
      p.state==='coming-soon'?'<b>'+p.label+'</b> is running but not wired for connect yet.':
      '<b>'+p.label+'</b> is offline right now.';
}

fetch('/v1/lms/providers').then(r=>r.json()).then(d=>{
  providers=d.providers||[];
  $('provider').innerHTML=providers.map(p=>{
    const tag=p.state==='live'?'':p.state==='coming-soon'?'  (coming soon)':'  (offline)';
    return '<option value="'+p.id+'">'+p.label+tag+'</option>';
  }).join('');
  paint();
}).catch(()=>{ $('note').className='note err'; $('note').textContent='Could not load school systems.'; });

$('provider').addEventListener('change',paint);

$('f').addEventListener('submit',async e=>{
  e.preventDefault();
  const p=providers.find(x=>x.id===$('provider').value);
  const missing=['school','username','password'].filter(f=>!$(f).value.trim());
  if(missing.length){
    $('note').className='note err';
    $('note').textContent='Fill in '+missing.join(', ')+' first.';
    $(missing[0]).focus(); return;
  }
  $('go').disabled=true; $('note').className='note'; $('note').textContent='Connecting…';
  try{
    const r=await fetch('/v1/lms/'+p.id+'/connect',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({school:$('school').value.trim(),username:$('username').value,password:$('password').value})});
    const d=await r.json();
    if(!r.ok){ throw new Error(explain(d,r.status)); }
    $('note').innerHTML='Connecting to <b>'+d.school+'</b>… job <b>'+d.job_id+'</b>';
    poll(p.id,d.job_id);
  }catch(err){ $('note').className='note err'; $('note').textContent=err.message; $('go').disabled=false; }
});

async function poll(pid,job){
  for(let i=0;i<60;i++){
    await new Promise(r=>setTimeout(r,2000));
    const d=await (await fetch('/v1/lms/'+pid+'/connect/'+job)).json();
    if(d.state==='connected'){
      // Bind the school to this session, then hand off to the adventure map,
      // which is where the vendor's flow goes after its own setup step.
      $('note').innerHTML='Connected. <b>'+(d.courses_persisted||d.course_count)+'</b> courses. Loading your map…';
      await fetch('/v1/lms/session',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({provider:pid,student_email:d.student_email})});
      window.location.href='/';
      return;
    }
    if(d.state==='connected_empty'){ $('note').innerHTML='Signed in, but no current courses this term.'; return; }
    if(d.state==='failed'||d.state==='mfa_required'){
      $('note').className='note err'; $('note').textContent=d.error||d.state; $('go').disabled=false; return; }
    $('note').textContent=d.state==='queued'?'Queued…':'Signing in…';
  }
  $('note').className='note err'; $('note').textContent='Timed out waiting for the connect.';
}
</script>
</body></html>
"""
