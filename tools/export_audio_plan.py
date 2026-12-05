"""Export exact phrases and filenames from a live ride log for offline TTS."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from speech import Utterance, export_plan

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log",type=Path)
    parser.add_argument("--output",type=Path,default=Path("audio-plan.json"))
    args=parser.parse_args()
    messages=[]
    with args.log.open(encoding="utf-8-sig") as stream:
        for number,line in enumerate(stream,1):
            if not line.strip(): continue
            try:
                event=json.loads(line)
                for item in event.get("utterances",[]):
                    messages.append(Utterance(item["language"],item["text"],item["event"],item["stop_id"]))
            except (ValueError,KeyError,TypeError) as error:
                parser.error(f"Invalid log line {number}: {error}")
    if not messages: parser.error("No utterances found; collect a ride log with coach.py v0.3 or later")
    export_plan(args.output,messages)
    print(args.output)

if __name__=="__main__": main()
