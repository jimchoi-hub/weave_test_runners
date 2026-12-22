#!/usr/bin/env python3
"""CLI for the Weave option-generation policy test runner."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import sys
import webbrowser

from contracts import DATA, ROOT, TONE, CheckError, load, policy, require
from runner import run_case, verify_config
from sol import Sol, MODEL
from report import render


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live",action="store_true",help="Use paid OpenAI API calls instead of replay")
    parser.add_argument("--ask-key",action="store_true",help="Prompt privately in Terminal when no environment key is set")
    parser.add_argument("--stage",action="append",help="Stage ID, repeat to select several. Defaults to all 14")
    parser.add_argument("--list",action="store_true",help="Show stages without making requests")
    parser.add_argument("--baseline",action="store_true",help="Use original v1.4 expression_tone instructions and fixture")
    parser.add_argument("--threshold",type=int,choices=range(1,6),default=4,help="Minimum Sol theme score per option")
    parser.add_argument("--wire",choices=["result","policy"],default="result",help="Strict API schema, default result envelopes")
    parser.add_argument("--policy",type=Path,default=DATA/"option_generation_policy.yaml")
    parser.add_argument("--cases",type=Path,default=DATA/"cases.json",help="Alternative stage-keyed context JSON")
    parser.add_argument("--out",type=Path,default=ROOT/"reports",help="Where to create timestamped run folders")
    parser.add_argument("--open",action="store_true",help="Open the local HTML report in your browser")
    args=parser.parse_args(argv)
    try:
        cases=load(args.cases)
        p=policy(args.policy)
        samples={} if args.live else load(DATA/"replay.json")
        if args.list:
            for stage,case in cases.items():
                print(f"{stage:25} {case['operation_id']:36} {case['interview']}")
            return 0
        chosen=list(dict.fromkeys(args.stage or cases))
        require(chosen, "No test cases selected")
        for stage in chosen:
            require(stage in cases, f"Unknown stage {stage}. Use --list.")
            verify_config(stage,cases[stage],p)
        live=None
        if args.live:
            key=os.environ.get("OPENAI_API_KEY")
            if args.ask_key and not key:
                require(sys.stdin.isatty(), "Use --ask-key only in an interactive terminal")
                key=getpass.getpass("OpenAI API key (hidden, used for this run only): ")
            live=Sol(key)
            n=sum(2+int(p[s]["description_generation"]["enabled"]) for s in chosen)
            print(f"Live · {MODEL} · up to {n} API calls · {args.wire} schema")
        else:
            print("Replay · saved examples only · no live judgments")
        now=datetime.now(timezone.utc)
        folder=args.out/now.strftime("%Y%m%dT%H%M%S_%fZ")
        folder.mkdir(mode=0o700,parents=True)
        report={"generated_at":now.isoformat(timespec="seconds"),"mode":"live" if live else "replay",
                "model":MODEL,"policy_version":p["identity"]["version"],"threshold":args.threshold,
                "tone_variant":"original v1.4" if args.baseline else "name and shared meaning",
                "wire":args.wire+" schema" if live else "policy fixtures → result schemas",
                "requested_stages":chosen,"stages":[]}
        for stage in chosen:
            r=run_case(stage,cases[stage],p,samples,client=live,candidate=not args.baseline,
                       threshold=args.threshold,wire=args.wire)
            report["stages"].append(r)
            print(f"{r['status']:6} {stage:26} "+r.get("issue",{}).get("message",""),flush=True)
            report["summary"]=dict(Counter(x["status"] for x in report["stages"]))
            report["api_calls"]=len(live.calls) if live else 0
            report["remaining"]=chosen[len(report["stages"]):]
            (folder/"results.json").write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf8")
            (folder/"report.html").write_text(render(report),encoding="utf8")
            if r.get("issue",{}).get("code") in ("http_400","http_401","http_403","http_404","http_429","network"):
                print("Stopping live requests. Stages that did not run are listed in results.json.")
                break
        print("Summary:",report["summary"],"· API calls:",report["api_calls"])
        print("Report:",(folder/"report.html").resolve())
        if args.open:
            webbrowser.open((folder/"report.html").resolve().as_uri())
        return 2 if report["remaining"] or "ERROR" in report["summary"] else int("FAIL" in report["summary"])
    except (CheckError,KeyError,AttributeError,TypeError,OSError,ValueError) as exc:
        print("Configuration or input error:",exc,file=sys.stderr)
        return 2


if __name__=="__main__":
    raise SystemExit(main())
