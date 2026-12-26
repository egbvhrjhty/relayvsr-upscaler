import os, sys, json, time, math, shutil, requests
import cloudinary, cloudinary.uploader
from gradio_client import Client, handle_file
from gradio_client.exceptions import AppError

CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "")
JOBS_URL = os.environ.get("JOBS_URL", "").strip()
RUN_ID = os.environ.get("RUN_ID", "run_unknown")
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip() or None

cloudinary.config(
    cloud_name=CLOUDINARY_CLOUD_NAME,
    api_key=CLOUDINARY_API_KEY,
    api_secret=CLOUDINARY_API_SECRET,
    secure=True,
)

SPACE_ID = "Upsampler/relayvsr"
INPUT_DIR = "input_videos"
OUT_DIR = "upscaled_videos"
FAILED_FILE = "failed_jobs.json"

VIDEOS_PER_JOB = 1
MAX_RETRIES = 5
WAIT_SECONDS = 15

for d in [INPUT_DIR, OUT_DIR]:
    os.makedirs(d, exist_ok=True)


def load_jobs():
    if JOBS_URL:
        print(f"⬇️ Jobs download: {JOBS_URL}")
        r = requests.get(JOBS_URL, timeout=60)
        r.raise_for_status()
        data = r.json()
        print(f"✅ {len(data)} jobs mile")
        return data
    if os.path.exists("jobs.json"):
        return json.load(open("jobs.json", "r", encoding="utf-8"))
    print("❌ jobs_url / jobs.json nahi mila")
    return []


JOBS = load_jobs()


def make_client():
    for attempt in range(1, 4):
        try:
            return Client(SPACE_ID, token=HF_TOKEN) if HF_TOKEN else Client(SPACE_ID)
        except Exception as e:
            print(f"❌ Client error try {attempt}/3: {str(e)[:120]}")
            time.sleep(10)
    raise RuntimeError("RelayVSR client banane me fail")


def download_video(url, path):
    r = requests.get(url, stream=True, timeout=120)
    r.raise_for_status()
    with open(path, "wb") as f:
        for chunk in r.iter_content(8192):
            f.write(chunk)
    return path


def upload_to_cloudinary(local_path, block_id):
    public_id = f"upscaled_clips/{RUN_ID}/video_{block_id}"
    res = cloudinary.uploader.upload(
        local_path,
        resource_type="video",
        public_id=public_id,
        overwrite=True,
    )
    return res["secure_url"]


def extract_video_path(result):
    if isinstance(result, (list, tuple)) and result:
        first = result[0]
        if isinstance(first, dict):
            return first.get("video") or first.get("path") or first.get("name")
        return first
    if isinstance(result, dict):
        return result.get("video") or result.get("path") or result.get("name")
    return result


def main():
    machine_id = int(sys.argv[1]) if len(sys.argv) > 1 else 1

    if not JOBS:
        print("❌ Jobs khali hai!")
        sys.exit(0)

    total_jobs = max(1, math.ceil(len(JOBS) / VIDEOS_PER_JOB))
    if machine_id < 1 or machine_id > total_jobs:
        print(f"❌ Job {machine_id} out of range (1-{total_jobs})")
        sys.exit(0)

    start = (machine_id - 1) * VIDEOS_PER_JOB
    end = min(start + VIDEOS_PER_JOB, len(JOBS))
    my_jobs = JOBS[start:end]

    print(f"🔁 Job {machine_id}/{total_jobs} | Jobs: {len(my_jobs)} | RUN_ID: {RUN_ID}")

    client = make_client()
    failed = []
    done = 0

    for i, job in enumerate(my_jobs, 1):
        block_id = job.get("block_id")
        video_url = job.get("video_url") or job.get("url")
        video_type = job.get("video_type", "long")
        factor = job.get("upscale_factor") or ("4x" if video_type == "short" else "2x")

        print(f"\n🎬 Job {i}/{len(my_jobs)} | block={block_id} | type={video_type} | factor={factor}")

        if not block_id or not video_url:
            print("⚠️ block_id/video_url missing — skip")
            failed.append(job)
            continue

        local_in = os.path.join(INPUT_DIR, f"{block_id}.mp4")
        try:
            print(f"⬇️ Download: {video_url}")
            download_video(video_url, local_in)
            print(f"✅ Input saved: {local_in} ({os.path.getsize(local_in)/1024:.1f} KB)")
        except Exception as e:
            print(f"❌ Download fail: {str(e)[:150]}")
            failed.append(job)
            continue

        success = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"⏳ Try {attempt}/{MAX_RETRIES} — RelayVSR upscale {factor}...")
                result = client.predict(
                    handle_file(local_in),
                    factor,
                    api_name="/upscale_video",
                )
                video_path = extract_video_path(result)
                if not video_path or not os.path.exists(str(video_path)):
                    raise RuntimeError(f"Video path missing: {video_path}")

                out_file = os.path.join(OUT_DIR, f"video_{block_id}.mp4")
                shutil.copy(video_path, out_file)
                print(f"🎉 Upscaled save: {out_file} ({os.path.getsize(out_file)/1024:.1f} KB)")

                url = upload_to_cloudinary(out_file, block_id)
                print(f"☁️ Cloudinary: {url}")
                success = True
                done += 1
                break

            except AppError as e:
                err = str(e).lower()
                print(f"⚠️ AppError (Try {attempt}/{MAX_RETRIES}): {str(e)[:150]}")
                if "quota" in err or "runs limit" in err or "zerogpu" in err or "capacity" in err:
                    print("⏸️ Space quota/capacity issue — next try...")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)
            except Exception as e:
                print(f"❌ Error (Try {attempt}/{MAX_RETRIES}): {str(e)[:150]}")
                if attempt < MAX_RETRIES:
                    time.sleep(WAIT_SECONDS)

        if not success:
            print(f"⏭️ {block_id} fail — failed list me")
            failed.append(job)

        time.sleep(2)

    if failed:
        with open(FAILED_FILE, "w", encoding="utf-8") as f:
            json.dump(failed, f, ensure_ascii=False, indent=2)
        print(f"\n📝 {len(failed)} failed jobs saved")

    print(f"\n✅ Job {machine_id} complete: {done}/{len(my_jobs)}")


if __name__ == "__main__":
    main()
