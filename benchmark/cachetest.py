import sys, random, json, time, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench
from bench import *
key = sys.argv[1]
conf = read_conf(scratch_launcher(key, 262144))
port, model = int(conf["PORT"]), conf["MODEL_ID"]
r = sh(f"bash '{BENCH}/run/local-ai-serve.sh' {key} start", 900)
assert listener_pid(port), r.stdout + r.stderr
rng = random.Random(11)
cpt = 4.97   # chars per token (Inkling's tokenizer gave 4.22; retired 2026-12-22)
P = make_text(int(30000 * cpt), rng)
def turn(msgs, label):
    c = chat(port, model, msgs, 16)
    print(f"[{key}] {label}: prompt {c['prompt_tokens']} ttft {c['ttft_s']}s", flush=True)
    return c
m1 = [{"role": "user", "content": P + "\nSay hello."}]
turn(m1, "cold 30k")
turn(m1, "identical repeat")
m2 = m1 + [{"role": "assistant", "content": "Hello."}, {"role": "user", "content": "Now say goodbye."}]
turn(m2, "next agent turn (prefix + 2 msgs)")
m3 = [{"role": "user", "content": make_text(int(30000 * cpt), rng) + "\nSay hello."}]
turn(m3, "different 30k prompt (cold again)")
turn(m2, "back to first conversation")
sh(f"bash '{BENCH}/run/local-ai-serve.sh' {key} stop", 300)
