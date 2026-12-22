import os
import json
import time
import base64
import asyncio
import threading
import textwrap
import subprocess
import edge_tts
import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont
from flask import Flask, request, Response, render_template_string, send_file, redirect, url_for
from openai import OpenAI
from google import genai
from google.genai import types

app = Flask(__name__)

APP_PASSWORD = os.environ.get("APP_PASSWORD", "").strip()
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

oai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
gem_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

STATE_FILE = "episode_state.json"
LATEST_VIDEO = "latest_kpop_drama.mp4"
STATUS = {"running": False, "message": ""}

CHARACTER_BIBLE = (
    "Style: High-end 3D semi-realistic Korean drama animation, Unreal Engine 5 render, dramatic cinematic lighting, vertical 9:16 aspect ratio. "
    "Characters: "
    "1. Ji-hoon (Poor Courier): Young handsome Korean man, messy dark brown hair, wearing a dark grey bomber jacket with teal collar, white t-shirt, dark grey trousers, and a large teal delivery backpack with a reflective stripe. "
    "2. Ji-hoon (Rich Heir - from Ep 19+): Same handsome Korean man, styled wavy dark hair, wearing a luxury tailored navy blue suit, light blue dress shirt, black leather shoes. "
    "3. Ha-na (Trainee Girl): Pretty young Korean woman, long wavy brown hair, wearing a cream puff-sleeve blouse with a purple ribbon bow, purple-and-white plaid pleated mini skirt, white socks and sneakers. "
    "4. Tae-min (Rich Rival): Arrogant handsome Korean man, sharp parted black hair, wearing an expensive dark navy designer suit and luxury watch."
)

@app.before_request
def check_auth():
    if not APP_PASSWORD:
        return
    auth = request.authorization
    if not auth or auth.username != "admin" or auth.password != APP_PASSWORD:
        return Response(
            "Kirish uchun admin foydalanuvchisi va APP_PASSWORD kerak.",
            401,
            {"WWW-Authenticate": 'Basic realm="Login Required"'}
        )

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"episode": 1, "last_summary": "Story begins. Ji-hoon works tirelessly as a poor orphan delivery rider to support his girlfriend Ha-na's K-pop trainee dream."}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def get_story_arc(ep):
    if ep <= 10:
        return "Arc 1 (Episodes 1-10): Poor orphan courier Ji-hoon sacrifices everything to pay for Ha-na's K-pop training. Ha-na genuinely loves him."
    elif ep <= 18:
        return "Arc 2 (Episodes 11-18): Ha-na debuts and becomes famous. Tempted by wealth, she betrays poor Ji-hoon and leaves him for rich agency heir Tae-min."
    elif ep <= 28:
        return "Arc 3 (Episodes 19-28): Heartbroken Ji-hoon discovers his biological parents are billionaire owners of Korea's biggest entertainment empire. He transforms into a wealthy heir in a navy suit."
    else:
        return "Arc 4 (Episodes 29-40): Ji-hoon's family buys Ha-na and Tae-min's agency. Ha-na regrets her betrayal when she sees Ji-hoon as the powerful new boss and star."

def generate_script(episode, last_summary):
    arc = get_story_arc(episode)
    prompt = (
        f"You are a viral K-pop vertical drama screenwriter. Write Episode {episode} of 40 in English.\n"
        f"Current Story Arc: {arc}\n"
        f"Previous Episode Summary: {last_summary}\n"
        f"{CHARACTER_BIBLE}\n\n"
        "Create a fast-paced 32-36 second vertical short drama script divided into exactly 8 dynamic scenes (4 seconds per scene).\n"
        "Return ONLY valid JSON with keys: title, summary, and scenes (list of 8 objects with narration (8-12 words max) and image_prompt)."
    )
    if oai_client:
        try:
            resp = oai_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"}
            )
            return json.loads(resp.choices.message.content.strip())
        except Exception as e:
            print("OpenAI script error:", e, flush=True)

    if gem_client:
        for model_name in ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"]:
            try:
                response = gem_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config={"response_mime_type": "application/json"},
                )
                return json.loads(response.text.strip())
            except Exception as e:
                print(f"Gemini {model_name} error:", e, flush=True)
                time.sleep(2)

    raise RuntimeError("Ssenariy yozishda xato: OPENAI_API_KEY yoki GEMINI_API_KEY ishlamadi.")

async def generate_tts(text, out_audio):
    communicate = edge_tts.Communicate(text, "en-US-AvaNeural", rate="+8%")
    await communicate.save(out_audio)

def add_captions_to_image(img_path, text):
    img = Image.open(img_path).convert("RGB").resize((720, 1280))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40)
    except Exception:
        font = ImageFont.load_default()

    lines = textwrap.wrap(text.upper(), width=24)
    y_text = 880
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        w = bbox - bbox
        h = bbox - bbox
        x = (720 - w) / 2
        draw.rectangle([x - 16, y_text - 8, x + w + 16, y_text + h + 12], fill=(0, 0, 0))
        draw.text((x, y_text), line, font=font, fill=(255, 225, 50))
        y_text += h + 22
    img.save(img_path, "JPEG", quality=92)

            if os.path.exists(img_path):
                os.remove(img_path)
            if os.path.exists(aud_path):
                os.remove(aud_path)

        STATUS["message"] = "Merging final video..."
        with open("concat_list.txt", "w") as f:
            for c in clip_files:
                f.write(f"file '{c}'\n")

        concat_cmd = [
            ffmpeg_exe, "-y", "-f", "concat", "-safe", "0",
            "-i", "concat_list.txt", "-c", "copy", LATEST_VIDEO
        ]
        subprocess.run(concat_cmd, check=True)

        for c in clip_files:
            if os.path.exists(c):
                os.remove(c)
        if os.path.exists("concat_list.txt"):
            os.remove("concat_list.txt")

        state["episode"] = ep + 1
        state["last_summary"] = script_data["summary"]
        save_state(state)

        STATUS["message"] = f"Ready! {script_data['title']}"
    except Exception as e:
        print("Worker error:", e, flush=True)
        STATUS["message"] = f"Error: {str(e)}"
    finally:
        STATUS["running"] = False

HTML_PAGE = (
    "<!DOCTYPE html><html><head><title>K-Pop Drama Generator</title>"
    "<meta name='viewport' content='width=device-width, initial-scale=1'>"
    "{% if running %}<meta http-equiv='refresh' content='5'>{% endif %}"
    "<style>body{font-family:sans-serif;background:#12121a;color:white;text-align:center;padding:40px 20px}"
    ".card{max-width:500px;margin:auto;background:#1e1e2e;padding:30px;border-radius:16px}"
    "button{background:#ff477e;color:white;border:none;padding:15px 25px;font-size:16px;border-radius:10px;cursor:pointer;font-weight:bold}"
    "button:disabled{background:#555;cursor:not-allowed}"
    "a.dl{display:inline-block;margin-top:20px;background:#00b4d8;color:white;padding:12px 20px;border-radius:10px;text-decoration:none;font-weight:bold}</style>"
    "</head><body><div class='card'><h2>K-Pop Drama Studio (English)</h2>"
    "<p>Next Episode: <b>{{ episode }} / 40</b></p>"
    "<form action='/generate' method='post'><button type='submit' {% if running %}disabled{% endif %}>"
    "{% if running %}Working... Please wait{% else %}Generate Dynamic Episode{% endif %}</button></form>"
    "{% if message %}<p style='margin-top:20px;color:#90be6d'>{{ message }}</p>{% endif %}"
    "{% if has_video and not running %}<a class='dl' href='/download'>Download Ready Video (.mp4)</a>{% endif %}"
    "</div></body></html>"
)

@app.route("/", methods=["GET"])
def index():
    state = load_state()
    return render_template_string(
        HTML_PAGE,
        episode=state["episode"],
        has_video=os.path.exists(LATEST_VIDEO),
        running=STATUS["running"],
        message=STATUS["message"]
    )

@app.route("/generate", methods=["GET", "POST"])
def generate():
    if not STATUS["running"]:
        STATUS["running"] = True
        STATUS["message"] = "Starting dynamic episode..."
        threading.Thread(target=build_episode_worker, daemon=True).start()
    return redirect(url_for("index"))

@app.route("/download", methods=["GET"])
def download():
    if os.path.exists(LATEST_VIDEO):
        return send_file(LATEST_VIDEO, as_attachment=True)
    return "Video not found", 404

port = int(os.environ.get("PORT", 10000))
app.run(host="0.0.0.0", port=port)


def get_audio_duration(ffmpeg_exe, audio_path):
    cmd = [ffmpeg_exe, "-i", audio_path]
    res = subprocess.run(cmd, stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    for line in res.stderr.splitlines():
        if "Duration:" in line:
            t = line.split("Duration:").split(",").strip()
            h, m, s = t.split(":")
            return float(h) * 3600 + float(m) * 60 + float(s)
    return 4.0

def get_motion_filter(idx, frames):
    mode = idx % 3
    if mode == 0:
        return f"scale=1080:1920,zoompan=z='min(zoom+0.0025,1.25)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=720x1280"
    elif mode == 1:
        return f"scale=1080:1920,zoompan=z='if(lte(zoom,1.0),1.25,max(1.001,zoom-0.0025))':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=720x1280"
    else:
        return f"scale=1080:1920,zoompan=z=1.18:d={frames}:x='(iw-iw/zoom)*(on/{max(frames,1)})':y='ih/2-(ih/zoom/2)':s=720x1280"

def build_episode_worker():
    global STATUS
    try:
        state = load_state()
        ep = state["episode"]
        if ep > 40:
            ep = 1

        STATUS["message"] = f"Writing script for Episode {ep}..."
        script_data = generate_script(ep, state["last_summary"])
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        clip_files = list()

        for idx, scene in enumerate(script_data["scenes"][:8]):
            STATUS["message"] = f"Creating scene {idx + 1} of 8..."
            img_path = f"temp_img_{idx}.jpg"
            aud_path = f"temp_aud_{idx}.mp3"
            clip_path = f"temp_clip_{idx}.mp4"

            create_scene_image(scene["image_prompt"], img_path)
            add_captions_to_image(img_path, scene["narration"])
            asyncio.run(generate_tts(scene["narration"], aud_path))

            dur = get_audio_duration(ffmpeg_exe, aud_path) + 0.15
            frames = int(dur * 25)
            vf_filter = get_motion_filter(idx, frames)

            cmd = [
                ffmpeg_exe, "-y",
                "-loop", "1", "-i", img_path,
                "-i", aud_path,
                "-vf", vf_filter,
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", "-r", "25",
                clip_path
            ]
            subprocess.run(cmd, check=True)
            clip_files.append(clip_path)

            if os.path.exists(img_path):
                os.remove(img_path)
if os.path.exists(aud_path):
os.remove(aud_path)
STATUS["message"] = "Merging final video..."
with open("concat_list.txt", "w") as f:
for c in clip_files:
f.write(f"file '{c}'\n")
concat_cmd = [
ffmpeg_exe, "-y", "-f", "concat", "-safe", "0",
"-i", "concat_list.txt", "-c", "copy", LATEST_VIDEO
]
subprocess.run(concat_cmd, check=True)
for c in clip_files:
if os.path.exists(c):
os.remove(c)
if os.path.exists("concat_list.txt"):
os.remove("concat_list.txt")
state["episode"] = ep + 1
state["last_summary"] = script_data["summary"]
save_state(state)
STATUS["message"] = f"Ready! {script_data['title']}"
except Exception as e:
print("Worker error:", e, flush=True)
STATUS["message"] = f"Error: {str(e)}"
finally:
STATUS["running"] = False
HTML_PAGE = (
"K-Pop Drama Generator"
""
"{% if running %}{% endif %}"
"body{font-family:sans-serif;background:#12121a;color:white;text-align:center;padding:40px 20px}"
".card{max-width:500px;margin:auto;background:#1e1e2e;padding:30px;border-radius:16px}"
"button{background:#ff477e;color:white;border:none;padding:15px 25px;font-size:16px;border-radius:10px;cursor:pointer;font-weight:bold}"
"button:disabled{background:#555;cursor:not-allowed}"
"a.dl{display:inline-block;margin-top:20px;background:#00b4d8;color:white;padding:12px 20px;border-radius:10px;text-decoration:none;font-weight:bold}"
"K-Pop Drama Studio (English)"
"Next Episode: {{ episode }} / 40"
"<button type='submit' {% if running %}disabled{% endif %}>"
"{% if running %}Working... Please wait{% else %}Generate Dynamic Episode{% endif %}"
"{% if message %}{{ message }}{% endif %}"
"{% if has_video and not running %}Download Ready Video (.mp4){% endif %}"
""
)
@app.route("/", methods=["GET"])
def index():
state = load_state()
return render_template_string(
HTML_PAGE,
episode=state["episode"],
has_video=os.path.exists(LATEST_VIDEO),
running=STATUS["running"],
message=STATUS["message"]
)
@app.route("/generate", methods=["GET", "POST"])
def generate():
if not STATUS["running"]:
STATUS["running"] = True
STATUS["message"] = "Starting dynamic episode..."
threading.Thread(target=build_episode_worker, daemon=True).start()
return redirect(url_for("index"))
@app.route("/download", methods=["GET"])
def download():
if os.path.exists(LATEST_VIDEO):
return send_file(LATEST_VIDEO, as_attachment=True)
return "Video not found", 404
port = int(os.environ.get("PORT", 10000))
app.run(host="0.0.0.0", port=port)
