"""Self-contained report. No network, script or external font dependencies."""
from html import escape
from collections import Counter
import json
import re

def esc(x):
    return escape(str(x),quote=True)


def human(s):
    return s.replace("_"," ").capitalize()


def badge(status, label=None):
    return f'<span class="badge {esc(status)}">{esc(label or status)}</span>'


def stage_card(r):
    name=r["stage"]
    label={"LOCAL":"Local checks passed","PASS":"Passed","ERROR":"Error","FAIL":"Failed"}
    checks={"titles":"Title schema","descriptions":"Description schema","policy":"Policy checks",
            "name_and_sentences":"Name & format","theme":"Theme","meaning":"Same facts","voices":"Distinct tones"}
    status=r["status"]
    tags="".join(badge(v,checks[k]+" · "+{"PENDING":"pending","PASS":"pass","FAIL":"fail","ERROR":"error"}.get(v,v))
                 for k,v in r["checks"].items() if v!="N/A")
    choices=[]
    grades={o["option_id"]:o for o in r.get("evaluation",{}).get("options",[])}
    for opt in r.get("options",[]):
        oid=opt["option_id"]
        colors="".join(f'<span><i style="background:{c}"></i>{c}</span>'
                     for c in opt.get("color_codes",[]) if re.fullmatch("#[A-F0-9]{6}",c))
        verdict=""
        if oid in grades:
            row=grades[oid]
            verdict=f'<aside><b>{row["score"]}/5</b> · {esc(row["reason"])}</aside>'
        which=f'{int(oid):02}' if oid.isdecimal() else 'Fixed'
        choices.append(f'''<article><small>{which}</small>
        <h3>{esc(opt["title"]["text"])}</h3><div class="colors">{colors}</div>
        <p>{esc(opt.get("description") or "")}</p>{verdict}</article>''')
    more=""
    if r.get("meaning"):
        more+='<p><b>Shared meaning</b> · '+esc(r["meaning"])+'</p>'
    if r.get("issue"):
        more+='<p class="issue">'+esc(r["issue"]["message"])+'</p>'
    if r.get("evaluation"):
        more+='<p><b>Judge</b> · '+esc(r["evaluation"]["summary"])+'</p>'
    payload=json.dumps({**r["results"],**({"evaluation":r["evaluation"]} if "evaluation" in r else {})},
                       ensure_ascii=False,indent=2)
    opened=' open' if name=="expression_tone" or status in ("FAIL","ERROR") else ''
    return f'''<details class="stage {status}"{opened}><summary><span>{esc(human(name))}</span>{badge(status,label[status])}</summary>
    <div class="body"><div class="tags">{tags}</div>{more}<div class="cards">{"".join(choices)}</div>
    <details class="raw"><summary>Inspect result JSON</summary><pre>{esc(payload)}</pre></details></div></details>'''


def render(rep):
    rows=rep["stages"]
    counts=Counter(r["status"] for r in rows)
    offline=rep["mode"]=="replay"
    graded=sum("evaluation" in r for r in rows)
    title="Fixture replay" if offline else "Live evaluation"
    note=("Saved examples only. No API calls. Theme, factual equivalence and tone need a live Sol evaluation."
          if offline else f'Independent Sol evaluations · Each option must score at least {rep["threshold"]}/5 for theme.')
    metrics=[(len(rows),"Stages checked"),(counts["LOCAL"] if offline else counts["PASS"],"Local passes" if offline else "Passed"),
             (counts["FAIL"]+counts["ERROR"],"Issues"),(graded,"Sol evaluations")]
    if rep.get("remaining"):
        note+=f' {len(rep["remaining"])} requested stage(s) have not run.'
    summary="".join(f'<div><strong>{n}</strong><span>{word}</span></div>' for n,word in metrics)
    chunks=[]
    for group in dict.fromkeys(r["interview"] for r in rows):
        cards="".join(stage_card(r) for r in rows if r["interview"]==group)
        chunks.append(f'<section><h2>{esc(human(group))}</h2>{cards}</section>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light">
<title>Weave · Option generation report</title><style>{CSS}</style></head>
<body><main><div class="brand"><b>RESONANCE</b> / WEAVE <span>{esc(rep["generated_at"])}</span></div>
<header><small>OPTION GENERATION &nbsp; / &nbsp; POLICY {esc(rep["policy_version"])}</small>
<h1>{title}</h1><p>{note}</p><div class="metrics">{summary}</div></header>
<p class="meta">Expression tone · {esc(rep["tone_variant"])} &nbsp; / &nbsp; {esc(rep["wire"])} &nbsp; / &nbsp; {esc(rep["model"])}</p>
{''.join(chunks)}<footer>Weave &nbsp; / &nbsp; option_generation_test_runner</footer></main></body></html>'''


CSS="""
*{box-sizing:border-box}body{margin:0;background:#f6f6f1;color:#18332d;font:15px/1.5 -apple-system,BlinkMacSystemFont,Arial,sans-serif}
main{width:min(1100px,94%);margin:2rem auto 5rem}.brand,footer,small{font:600 11px/1.5 ui-monospace,monospace;letter-spacing:1.3px}
.brand{padding:0 4px 18px}.brand span{float:right;letter-spacing:0;font-weight:400}
header{padding:clamp(18px,4vw,44px);border-radius:22px;background:#123e37;color:white}
header small{color:#b1ddce}h1{margin:10px 0;font:normal clamp(35px,6vw,58px)/1.1 Georgia,serif;letter-spacing:-1.2px}
header p{color:#dfebe4;max-width:650px}p{margin:.7em 0}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:1em;border-top:1px solid #57746d;padding-top:1.2em;margin-top:2em}
.metrics strong{display:block;font-size:28px;font-weight:500}.metrics span{font-size:13px;color:#bddbd0}.meta,footer{color:#577169;font-size:12px}
h2{margin:2em 0 .65em;font-size:18px;font-weight:600}details.stage{background:#fff;border:1px solid #dae1da;border-radius:12px;margin:8px 0}
summary{cursor:pointer;display:flex;align-items:center;gap:10px;padding:17px;list-style:none;font-weight:500}summary::-webkit-details-marker{display:none}
summary::before{content:'+';font:18px monospace;color:#54756c}details[open]>summary::before{content:'−'}
summary .badge{margin-left:auto}summary:hover{color:#00765b}.badge{display:inline-block;padding:4px 10px;border-radius:18px;background:#f0f2ee;color:#455c56;font-size:12px}
.PASS.badge,.LOCAL.badge{background:#def2e8;color:#136248}.PENDING.badge{background:#fff2d8;color:#775517}
.FAIL.badge,.ERROR.badge,.issue{background:#ffe6dc;color:#952f1d}.issue{padding:9px;border-radius:8px}
.body{padding:0 18px 12px}.tags,.colors{display:flex;gap:6px;flex-wrap:wrap}.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:16px}
article{border-radius:10px;background:#f5f7f4;padding:16px;overflow-wrap:anywhere}article small{color:#56796e}h3{font-size:16px;margin:.3em 0}
article p{font:17px/1.5 Georgia,serif}aside{border-top:1px solid #cedcd5;padding-top:10px;font-size:13px}
.colors span{font:11px monospace;display:flex;gap:4px;align-items:center}.colors i{display:inline-block;width:21px;height:21px;border-radius:50%;border:1px solid #0002}
.raw summary{font-size:13px;padding:12px 0 0;color:#49685e}pre{padding:18px;background:#163531;color:#deeee6;overflow:auto;max-height:430px;border-radius:10px;font:13px/1.6 monospace}
footer{margin-top:3em}@media(max-width:700px){.cards{grid-template-columns:1fr}.metrics{grid-template-columns:1fr 1fr}.brand span{float:none;display:block}summary{padding:12px}.badge{font-size:11px}.meta{overflow-wrap:anywhere}}
"""
