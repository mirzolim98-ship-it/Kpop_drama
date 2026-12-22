import asyncio
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import edge_tts
import imageio_ffmpeg
from flask import Flask, redirect, render_template_string, send_file, url_for
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont, ImageOps


app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

STATE_FILE = DATA_DIR / "episode_state.json"
LATEST_VIDEO = DATA_DIR / "latest_kpop_drama.mp4"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
SCRIPT_MODEL = os.environ.get("GEMINI_SCRIPT_MODEL", "gemini-2.5-flash")
IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")

WIDTH = 720
HEIGHT = 1280
FPS = 25
SCENE_COUNT = 8
TOTAL_EPISODES = 40
VOICE = "en-US-AvaNeural"

STATE_LOCK = threading.Lock()
STATUS = {"running": False, "message": ""}

INITIAL_SUMMARY = (
    "Ji-hoon is an orphan who works as a delivery rider to support "
    "his girlfriend Ha-na's dream of becoming a K-pop idol."
)

CHARACTER_BIBLE = (
    "Visual style: cinematic 3D semi-realistic Korean drama animation, "
    "expressive faces, natural proportions, vertical 9:16. "
    "Ji-hoon, episodes 1–18: young Korean courier with messy dark brown hair, "
    "a dark gray bomber jacket with a teal collar, a white T-shirt, "
    "dark gray trousers, and a large teal delivery backpack. "
    "Ji-hoon, episodes 19–40: the same man with styled wavy dark hair, "
    "a tailored navy suit, a light blue shirt, and black leather shoes. "
    "Ha-na: young Korean woman with long wavy brown hair, a cream puff-sleeve "
    "blouse with a purple ribbon bow, a purple plaid pleated skirt, "
    "white socks, and sneakers. "
    "Tae-min: Korean agency heir with sharp parted black hair, "
    "a dark navy designer suit, and a luxury watch."
)


def load_state():
    if not STATE_FILE.exists():
        return {"episode": 1, "last_summary": INITIAL_SUMMARY}

    with STATE_FILE.open(encoding="utf-8") as file:
        state = json.load(file)

    return {
        "episode": int(state["episode"]),
        "last_summary": str(state["last_summary"]),
    }


def save_state(episode, summary):
    temporary_state = STATE_FILE.with_suffix(".tmp")
    try:
        with temporary_state.open("w", encoding="utf-8") as file:
            json.dump(
                {"episode": episode, "last_summary": summary},
                file,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(temporary_state, STATE_FILE)
    finally:
        temporary_state.unlink(missing_ok=True)


def set_message(message):
    with STATE_LOCK:
        STATUS["message"] = message


def get_story_arc(episode):
    if episode <= 10:
        return (
            "Ji-hoon sacrifices his time and money to pay for Ha-na's "
            "K-pop training. Ha-na genuinely loves him."
        )
    if episode <= 18:
        return (
            "Ha-na debuts and becomes famous. Tempted by wealth, she "
            "betrays Ji-hoon and leaves him for agency heir Tae-min."
        )
    if episode <= 28:
        return (
            "Ji-hoon discovers that his biological parents own a major "
            "entertainment company. He begins a new life as their heir."
        )
    return (
        "Ji-hoon's family acquires Ha-na and Tae-min's agency. "
        "Ha-na sees Ji-hoon as the powerful new boss and regrets her betrayal."
    )


def validate_script(data):
    if not isinstance(data, dict):
        raise ValueError("Ssenariy JSON obyekti bo‘lishi kerak")

    for key in ("title", "summary"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"Ssenariyda {key} maydoni bo‘sh")

    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != SCENE_COUNT:
        raise ValueError(f"Ssenariyda {SCENE_COUNT} ta sahna bo‘lishi kerak")

    for scene in scenes:
        if not isinstance(scene, dict):
            raise ValueError("Sahna formati noto‘g‘ri")
        for key in ("narration", "image_prompt"):
            if not isinstance(scene.get(key), str) or not scene[key].strip():
                raise ValueError(f"Sahnada {key} maydoni bo‘sh")

    return data


def generate_script(client, episode, previous_summary):
    prompt = f"""
Write episode {episode} of a {TOTAL_EPISODES}-episode English K-pop drama.

Current story arc: {get_story_arc(episode)}
Previous episode summary: {previous_summary}
Character designs: {CHARACTER_BIBLE}

Create exactly {SCENE_COUNT} scenes for a vertical short.
Give each scene a single clear visual action and 8–12 words of English
narration. Open with a strong visual hook and end with a cliffhanger.

Return only a JSON object with these keys:
"title": episode title
"summary": concise continuity summary for the next episode
"scenes": array of objects, each with "narration" and "image_prompt"
"""
    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model=SCRIPT_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                ),
            )
            if not response.text:
                raise ValueError("Gemini ssenariy matnini qaytarmadi")
            return validate_script(json.loads(response.text))
        except Exception:
            if attempt == 1:
                raise
            time.sleep(2)


def create_scene_image(client, episode, prompt, output_path):
    response = client.models.generate_content(
        model=IMAGE_MODEL,
        contents=(
            f"{CHARACTER_BIBLE}\n"
            f"Episode {episode}. Apply Ji-hoon's appearance for this episode. "
            f"Scene: {prompt}\n"
            "Create one vertical 9:16 scene. No lettering or logos."
        ),
        config=types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=types.ImageConfig(aspect_ratio="9:16"),
        ),
    )

    for candidate in response.candidates or []:
        if candidate.content is None:
            continue
        for part in candidate.content.parts or []:
            if part.inline_data and part.inline_data.data:
                output_path.write_bytes(part.inline_data.data)
                return

    raise RuntimeError("Gemini sahna rasmini qaytarmadi")


def add_captions_to_image(source_path, output_path, caption):
    with Image.open(source_path) as source:
        image = ImageOps.fit(
            source.convert("RGB"),
            (WIDTH, HEIGHT),
            method=Image.Resampling.LANCZOS,
        )

    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 38)
    except OSError:
        font = ImageFont.load_default()

    text = " ".join(caption.upper().split())
    available_width = WIDTH - 88
    lines = []
    current_line = ""

    for word in text.split():
        candidate = f"{current_line} {word}".strip()
        if current_line and draw.textlength(candidate, font=font) > available_width:
            lines.append(current_line)
            current_line = word
        else:
            current_line = candidate

    if current_line:
        lines.append(current_line)

    if lines:
        line_box = draw.textbbox((0, 0), "AG", font=font)
        line_height = line_box[3] - line_box[1] + 16
        y = 1040 - line_height * len(lines)

        for line in lines:
            width = draw.textlength(line, font=font)
            x = (WIDTH - width) / 2
            draw.rectangle(
                (x - 14, y - 4, x + width + 14, y + line_height - 4),
                fill="black",
            )
            draw.text((x, y), line, font=font, fill=(255, 225, 50))
            y += line_height

    image.save(output_path, "JPEG", quality=92)


async def generate_tts(text, output_path):
    voice = edge_tts.Communicate(text, VOICE, rate="+8%")
    await voice.save(str(output_path))


def get_audio_duration(ffmpeg, audio_path):
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(audio_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
        result.stderr,
    )
    if match is None:
        raise RuntimeError("Audio davomiyligini aniqlab bo‘lmadi")

    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def get_motion_filter(index, frames):
    progress = f"on/{max(frames - 1, 1)}"
    x = "iw/2-iw/zoom/2"
    y = "ih/2-ih/zoom/2"

    if index % 3 == 0:
        zoom = f"1+0.15*{progress}"
    elif index % 3 == 1:
        zoom = f"1.15-0.15*{progress}"
    else:
        zoom = "1.12"
        x = f"(iw-iw/zoom)*{progress}"

    return (
        "scale=1080:1920,"
        f"zoompan=z='{zoom}':x='{x}':y='{y}':"
        f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    )


def run_ffmpeg(ffmpeg, arguments):
    result = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *arguments],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode:
        details = result.stderr.strip() or f"Exit code {result.returncode}"
        raise RuntimeError(f"FFmpeg xatosi: {details}")


def create_clip(client, ffmpeg, episode, index, scene, directory):
    original_image = directory / f"original_{index}.img"
    caption_image = directory / f"caption_{index}.jpg"
    audio_path = directory / f"audio_{index}.mp3"
    clip_path = directory / f"scene_{index}.mp4"
    narration = scene["narration"].strip()

    create_scene_image(client, episode, scene["image_prompt"], original_image)
    add_captions_to_image(original_image, caption_image, narration)
    asyncio.run(generate_tts(narration, audio_path))

    seconds = max(4.0, get_audio_duration(ffmpeg, audio_path))
    frames = math.ceil(seconds * FPS)

    run_ffmpeg(
        ffmpeg,
        [
            "-i", str(caption_image),
            "-i", str(audio_path),
            "-vf", get_motion_filter(index, frames),
            "-af", "apad",
            "-t", str(frames / FPS),
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-ar", "48000",
            "-ac", "2",
            str(clip_path),
        ],
    )
    return clip_path


def build_episode_worker():
    try:
        if not GEMINI_API_KEY:
            set_message("Xato: Render Environment bo‘limida GEMINI_API_KEY yo‘q.")
            return

        state = load_state()
        episode = state["episode"]
        if episode > TOTAL_EPISODES:
            set_message("40 ta qism yakunlangan.")
            return

        client = genai.Client(api_key=GEMINI_API_KEY)
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

        set_message(f"{episode}-qism ssenariysi yozilmoqda...")
        script = generate_script(client, episode, state["last_summary"])

        with tempfile.TemporaryDirectory(prefix="episode_", dir=DATA_DIR) as folder:
            directory = Path(folder)
            clips = []

            for index, scene in enumerate(script["scenes"]):
                set_message(
                    f"{episode}-qism: {index + 1}/{SCENE_COUNT} sahna tayyorlanmoqda..."
                )
                clips.append(create_clip(client, ffmpeg, episode, index, scene, directory))

            set_message("Sahnalar bitta videoga yig‘ilmoqda...")
            concat_file = directory / "clips.txt"
            concat_file.write_text(
                "".join(f"file '{clip.name}'\n" for clip in clips),
                encoding="utf-8",
            )

            finished_video = directory / "episode.mp4"
            run_ffmpeg(
                ffmpeg,
                [
                    "-f", "concat",
                    "-safe", "1",
                    "-i", str(concat_file),
                    "-c", "copy",
                    "-movflags", "+faststart",
                    str(finished_video),
                ],
            )

            with STATE_LOCK:
                os.replace(finished_video, LATEST_VIDEO)
                save_state(episode + 1, script["summary"])
                STATUS["message"] = f"{episode}-qism tayyor. {script['title']}"

    except Exception:
        app.logger.exception("Qism yaratishda xato")
        set_message("Qism yaratilmadi. Xato tafsilotlari Render Logs bo‘limida.")
    finally:
        with STATE_LOCK:
            STATUS["running"] = False


HTML_PAGE = """
<!doctype html>
<html lang="uz">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    {% if running %}<meta http-equiv="refresh" content="5">{% endif %}
    <title>K-Pop Drama Studio</title>
    <style>
        body {
            margin: 0;
            padding: 40px 20px;
            background: #12121a;
            color: #fff;
            font: 16px system-ui, sans-serif;
            text-align: center;
        }
        main {
            box-sizing: border-box;
            max-width: 480px;
            margin: auto;
            padding: 32px;
            background: #1e1e2e;
            border-radius: 16px;
        }
        button, a {
            display: inline-block;
            padding: 12px 18px;
            border: 0;
            border-radius: 10px;
            background: #ff477e;
            color: #170e14;
            font: inherit;
            font-weight: 650;
            text-decoration: none;
        }
        button { cursor: pointer; }
        button:disabled { background: #626273; color: white; cursor: wait; }
        a { margin-top: 12px; background: #75d9eb; }
        p { line-height: 1.5; }
    </style>
</head>
<body>
    <main>
        <h1>K-Pop Drama Studio</h1>
        {% if complete %}
            <p>40 ta qism yakunlandi.</p>
        {% else %}
            <p>Navbatdagi qism <strong>{{ episode }} / {{ total }}</strong></p>
            <form action="{{ url_for('generate') }}" method="post">
                <button type="submit" {% if running %}disabled{% endif %}>
                    {% if running %}Tayyorlanmoqda…{% else %}Qism yaratish{% endif %}
                </button>
            </form>
        {% endif %}
        {% if message %}<p role="status">{{ message }}</p>{% endif %}
        {% if has_video and not running %}
            <a href="{{ url_for('download') }}">Oxirgi videoni yuklab olish</a>
        {% endif %}
    </main>
</body>
</html>
"""


@app.get("/")
def index():
    with STATE_LOCK:
        state = load_state()
        running = STATUS["running"]
        message = STATUS["message"]
        has_video = LATEST_VIDEO.is_file()

    return render_template_string(
        HTML_PAGE,
        episode=state["episode"],
        total=TOTAL_EPISODES,
        complete=state["episode"] > TOTAL_EPISODES,
        has_video=has_video,
        running=running,
        message=message,
    )


@app.post("/generate")
def generate():
    with STATE_LOCK:
        if STATUS["running"]:
            return redirect(url_for("index"))
        if load_state()["episode"] > TOTAL_EPISODES:
            return redirect(url_for("index"))
        STATUS.update(running=True, message="Qism yaratish boshlandi...")

    try:
        threading.Thread(target=build_episode_worker, daemon=True).start()
    except RuntimeError:
        with STATE_LOCK:
            STATUS.update(running=False, message="Qism yaratishni boshlab bo‘lmadi.")
        app.logger.exception("Fon jarayonini ishga tushirishda xato")

    return redirect(url_for("index"))


@app.get("/download")
def download():
    if not LATEST_VIDEO.is_file():
        return "Video topilmadi", 404
    return send_file(LATEST_VIDEO, as_attachment=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
