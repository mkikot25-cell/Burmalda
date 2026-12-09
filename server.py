import asyncio
import http
import json
import os
import subprocess
import numpy as np
import websockets

PALETTE = np.array([
    (245, 245, 245), (225, 125, 40),  (205, 85, 165),  (110, 175, 245),
    (235, 200, 50),  (130, 215, 75),  (235, 150, 175), (40, 40, 40),
    (150, 150, 150), (50, 165, 175),  (145, 65, 185),  (45, 110, 210),
    (115, 70, 45),   (55, 160, 65),   (220, 35, 35),   (15, 15, 15)
], dtype=np.int32)

BLIT_CHARS = "0123456789abcdef"

CYR_MAP = {
    'А':'A','Б':'B','В':'V','Г':'G','Д':'D','Е':'E','Ё':'Yo','Ж':'Zh','З':'Z','И':'I',
    'Й':'Y','К':'K','Л':'L','М':'M','Н':'N','О':'O','П':'P','Р':'R','С':'S','Т':'T',
    'У':'U','Ф':'F','Х':'Kh','Ц':'Ts','Ч':'Ch','Ш':'Sh','Щ':'Sch','Ъ':'','Ы':'Y','Ь':'',
    'Э':'E','Ю':'Yu','Я':'Ya',
    'а':'a','б':'b','в':'v','г':'g','д':'d','е':'e','ё':'yo','ж':'zh','з':'z','и':'i',
    'й':'y','к':'k','л':'l','м':'m','н':'n','о':'o','п':'p','р':'r','с':'s','т':'t',
    'у':'u','ф':'f','х':'kh','ц':'ts','ч':'ch','ш':'sh','щ':'sch','ъ':'','ы':'y','ь':'',
    'э':'e','ю':'yu','я':'ya','—':'-','–':'-','«':'"','»':'"'
}

def to_ascii(text):
    if not text:
        return ""
    res = "".join(CYR_MAP.get(ch, ch) for ch in str(text))
    return res.encode("ascii", "ignore").decode("ascii")

def rgb_to_teletext(frame_rgb, char_w, char_h):
    diff = frame_rgb[:, :, None, :].astype(np.int32) - PALETTE[None, None, :, :]
    dist = (diff[:, :, :, 0]**2)*0.3 + (diff[:, :, :, 1]**2)*0.59 + (diff[:, :, :, 2]**2)*0.11
    idx = np.argmin(dist, axis=2)

    blocks = idx.reshape(char_h, 3, char_w, 2).transpose(0, 2, 1, 3).reshape(char_h, char_w, 6)

    lines = []
    for y in range(char_h):
        chars, fgs, bgs = [], [], []
        for x in range(char_w):
            b = blocks[y, x]
            vals, counts = np.unique(b, return_counts=True)
            order = np.argsort(-counts)
            c1 = int(vals[order[0]])
            c2 = int(vals[order[1]]) if len(vals) > 1 else c1

            fg, bg = c2, c1
            bit6 = (b[5] == fg)
            code = 0
            for i in range(5):
                is_fg = (b[i] == fg)
                if bit6:
                    is_fg = not is_fg
                if is_fg:
                    code |= (1 << i)
            if bit6:
                fg, bg = bg, fg

            chars.append(chr(128 + code))
            fgs.append(BLIT_CHARS[fg])
            bgs.append(BLIT_CHARS[bg])
        lines.append({"t": "".join(chars), "f": "".join(fgs), "b": "".join(bgs)})
    return lines

def yt_search(query):
    cmd = [
        "yt-dlp",
        "--extractor-args", "youtube:player_client=android,web",
        "--flat-playlist", "-J", f"ytsearch10:{query}"
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not res.stdout:
        return []
    data = json.loads(res.stdout)
    items = []
    for e in data.get("entries", []):
        vid = e.get("id")
        if vid:
            items.append({
                "id": vid,
                "title": to_ascii(e.get("title", "Untitled")),
                "author": to_ascii(e.get("uploader") or e.get("channel") or "YouTube"),
                "duration": int(e.get("duration") or 0)
            })
    return items  

def yt_resolve(video_id):
    url = "https:" + chr(47) + chr(47) + "https://youtube.com" + chr(47) + "watch?v=" + str(video_id)
    cmd = [
        "yt-dlp",
        "-f", "best[height<=360]/best",
        "--extractor-args", "youtube:player_client=android,web",
        "--get-url", "--no-playlist", url
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    urls = [u.strip() for u in res.stdout.splitlines() if u.strip()]
    return urls[0] if urls else None

async def handler(websocket):
    v_proc, a_proc = None, None
    stop_ev = asyncio.Event()

    async def stop_procs():
        stop_ev.set()
        for p in (v_proc, a_proc):
            if p and p.poll() is None:
                p.kill()

    try:
        async for raw_msg in websocket:
            msg = json.loads(raw_msg)
            cmd = msg.get("cmd")

            if cmd == "search":
                q = msg.get("query", "Minecraft")
                results = await asyncio.to_thread(yt_search, q)
                await websocket.send(json.dumps({"type": "results", "items": results}))

            elif cmd == "play":
                await stop_procs()
                stop_ev.clear()

                vid = msg.get("id")
                char_w = min(80, int(msg.get("w", 50)))
                char_h = min(45, int(msg.get("h", 24)))
                fps = min(10, int(msg.get("fps", 8)))

                await websocket.send(json.dumps({"type": "status", "text": "Getting stream URL..."}))
                stream_url = await asyncio.to_thread(yt_resolve, vid)
                if not stream_url:
                    await websocket.send(json.dumps({"type": "error", "text": "YouTube blocked or stream unavailable"}))
                    continue

                px_w, px_h = char_w * 2, char_h * 3
                frame_bytes = px_w * px_h * 3

                v_proc = subprocess.Popen([
                    "ffmpeg", "-re", "-i", stream_url,
                    "-vf", f"scale={px_w}:{px_h}:flags=fast_bilinear,fps={fps}",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-loglevel", "quiet", "-"
                ], stdout=subprocess.PIPE)

                a_proc = subprocess.Popen([
                    "ffmpeg", "-re", "-i", stream_url,
                    "-vn", "-ac", "1", "-ar", "48000", "-acodec", "dfpwm",
                    "-f", "dfpwm", "-loglevel", "quiet", "-"
                ], stdout=subprocess.PIPE)

                async def pump_video():
                    loop = asyncio.get_running_loop()
                    while not stop_ev.is_set():
                        raw = await loop.run_in_executor(None, v_proc.stdout.read, frame_bytes)
                        if not raw or len(raw) < frame_bytes:
                            break
                        arr = np.frombuffer(raw, dtype=np.uint8).reshape((px_h, px_w, 3))
                        lines = await loop.run_in_executor(None, rgb_to_teletext, arr, char_w, char_h)
                        await websocket.send(json.dumps({"type": "frame", "lines": lines}))

                async def pump_audio():
                    loop = asyncio.get_running_loop()
                    while not stop_ev.is_set():
                        chunk = await loop.run_in_executor(None, a_proc.stdout.read, 6000)
                        if not chunk:
                            break
                        await websocket.send(json.dumps({"type": "audio", "data": chunk.decode("latin1")}))

                asyncio.create_task(pump_video())
                asyncio.create_task(pump_audio())

            elif cmd == "stop":
                await stop_procs()

    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        await stop_procs()

def health_check(connection, request):
    if request.headers.get("Upgrade", "").lower() != "websocket":
        return connection.respond(http.HTTPStatus.OK, "BlockTube Koyeb Server OK\n")

async def main():
    port = int(os.environ.get("PORT", 8000))
    print(f"BlockTube Server running on 0.0.0.0:{port}")
    async with websockets.serve(
        handler,
        "0.0.0.0",
        port,
        process_request=health_check,
        max_size=2**22
    ):
        await asyncio.Future()

if __name__ == "__main__":
    asyncio.run(main())
