"""
Integration test for Video Stitch Studio engines.
Tests probe, auto-naming, compression with hardware acceleration,
and instant lossless concat.
"""

import os
import sys
import shutil
import subprocess
import asyncio

# Add backend directory to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend")))

from engine.detector import detect_hardware
from engine.probe import probe_file, validate_merge_compatibility
from engine.naming import suggest_single_name, suggest_merge_name
from engine import compressor
from engine.compressor import CompressionJob, plan_telegram_encode
from engine.merger import MergeJob


async def run_tests():
    test_dir = os.path.abspath("temp_test_videos")
    os.makedirs(test_dir, exist_ok=True)

    v1 = os.path.join(test_dir, "CapCut_Ch01-06_Export.mp4")
    v2 = os.path.join(test_dir, "Ch07-12.mp4")

    # Generate quick 2s sample videos
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=2560x1440:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=1000:duration=2",
        "-c:v", "libx264", "-c:a", "aac", "-b:a", "192k",
        v1
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=2:size=2560x1440:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=1200:duration=2",
        "-c:v", "libx264", "-c:a", "aac", "-b:a", "192k",
        v2
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

    print("=== TEST 1: Hardware Detection ===")
    hw = detect_hardware()
    print(f"OS: {hw['os']}, Device: {hw['device_name']}, Hardware Accel: {hw['has_hardware_acceleration']}")
    print(f"Recommended Codec: {hw['recommended_codec']}")
    assert hw['recommended_codec'] in hw['available_encoders']

    print("\n=== TEST 2: Probe & Validation ===")
    p1 = probe_file(v1)
    p2 = probe_file(v2)
    print(f"V1: {p1['resolution']} @ {p1['fps']} FPS, {p1['video_codec']}, duration: {p1['duration_formatted']}")
    print(f"V2: {p2['resolution']} @ {p2['fps']} FPS, {p2['video_codec']}, duration: {p2['duration_formatted']}")
    assert p1['is_valid'] and p2['is_valid']
    assert p1['resolution'] == "2560x1440"

    validation = validate_merge_compatibility([p1, p2])
    print(f"Validation: can_instant_copy={validation['can_instant_copy']}, badge={validation['badge']}")
    assert validation['can_instant_copy'] is True

    print("\n=== TEST 3: Auto-Naming Heuristics ===")
    name_single = suggest_single_name(v1)
    print(f"Single suggested: {name_single}")
    assert name_single == "CapCut_Ch01-06_Export(compressed).mp4"

    name_merge = suggest_merge_name([v1, v2])
    print(f"Merge suggested: {name_merge}")
    assert name_merge == "Ch01-12(merged).mp4"

    print("\n=== TEST 4: Compression Job (Hardware Accelerated) ===")
    out_comp = os.path.join(test_dir, "output_compressed.mp4")
    async def comp_progress(data):
        if data.get("percentage") is not None:
            print(f"  [Compress Progress] {data['percentage']}% ({data.get('current_time_formatted')})", end="\r")

    comp_job = CompressionJob("test_comp", v1, out_comp, preset="best_2k", progress_callback=comp_progress)
    comp_res = await comp_job.run()
    print(f"\nCompress result: success={comp_res['success']}")
    assert comp_res['success'] is True
    assert os.path.exists(out_comp)

    print("\n=== TEST 5: Instant Merge Job (Lossless Concat) ===")
    out_merge = os.path.join(test_dir, "Ch01-12(merged).mp4")
    async def merge_progress(data):
        if data.get("percentage") is not None:
            print(f"  [Merge Progress] {data['percentage']}% (status: {data.get('status')})", end="\r")

    merge_job = MergeJob("test_merge", [v1, v2], out_merge, mode="instant_copy", progress_callback=merge_progress)
    merge_res = await merge_job.run()
    print(f"\nMerge result: success={merge_res['success']}, mode={merge_res.get('mode')}")
    assert merge_res['success'] is True
    assert os.path.exists(out_merge)

    p_merged = probe_file(out_merge)
    print(f"Merged output duration: {p_merged['duration_formatted']} (expected ~00:04)")
    assert p_merged['duration_sec'] >= 3.5

    print("\n=== TEST 6: Batch Auto-Naming & Sequential Simulation ===")
    from engine.naming import suggest_batch_names
    b_names = suggest_batch_names([v1, v2, "random_video.mp4"])
    print(f"Batch suggested names: {b_names}")
    assert len(b_names) == 3
    assert b_names[0] == "CapCut_Ch01-06_Export(compressed).mp4"
    assert b_names[1] == "Ch07-12(compressed).mp4"
    assert b_names[2] == "random_video(compressed).mp4"

    print("\n=== TEST 7: Telegram Preset ===")
    long_plan = plan_telegram_encode(12147, 1920, 1080, 25, 2_616_902)
    print(f"3h22m plan: {long_plan}")
    assert (long_plan["video_bps"] + compressor.TELEGRAM_AUDIO_BPS) * 12147 / 8 <= compressor.TELEGRAM_TARGET_BYTES
    assert long_plan["resolution"] == "1920x1080" and long_plan["fps"] == 0
    assert plan_telegram_encode(5 * 3600, 1920, 1080, 60)["resolution"] == "1280x720"
    assert plan_telegram_encode(60, 1080, 1920, 30, 5_000_000) == {
        "video_bps": 5_000_000, "resolution": "1080x1920", "fps": 0
    }
    try:
        plan_telegram_encode(24 * 3600, 1920, 1080, 30)
        assert False, "24h video should be rejected"
    except ValueError:
        pass

    # Shrink the limits, then inflate the first attempt's bitrate to force the re-encode path
    limits = (compressor.TELEGRAM_MAX_BYTES, compressor.TELEGRAM_TARGET_BYTES)
    noisy = os.path.join(test_dir, "noisy.mp4")
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "testsrc2=duration=20:size=1280x720:rate=30,noise=alls=40:allf=t",
        "-f", "lavfi", "-i", "sine=frequency=1000:duration=20",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
        noisy
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    out_tg = os.path.join(test_dir, "telegram.mp4")
    try:
        compressor.TELEGRAM_MAX_BYTES, compressor.TELEGRAM_TARGET_BYTES = 5_000_000, 4_750_000
        tg_job = CompressionJob("test_tg", noisy, out_tg, preset="telegram")
        tg_job.bitrate_scale = 1.5
        tg_res = await tg_job.run()
        print(f"Telegram result: success={tg_res['success']}, attempts={tg_job.attempt}, size={os.path.getsize(out_tg)}")
        assert tg_job.attempt > 1
        assert tg_res["success"] is True
        assert os.path.getsize(out_tg) <= compressor.TELEGRAM_MAX_BYTES
    finally:
        compressor.TELEGRAM_MAX_BYTES, compressor.TELEGRAM_TARGET_BYTES = limits

    print("\n=== TEST 8: Remux Preset (MKV -> MP4) ===")
    srt = os.path.join(test_dir, "sub.srt")
    with open(srt, "w", encoding="utf-8") as f:
        f.write("1\n00:00:00,000 --> 00:00:01,000\nHalo\n")
    # Opus needs converting, AAC does not
    mkv = os.path.join(test_dir, "film.mkv")
    subprocess.run([
        "ffmpeg", "-y", "-i", v1, "-i", srt,
        "-map", "0:v", "-map", "0:a", "-map", "0:a", "-map", "1:s",
        "-c:v", "copy", "-c:a:0", "copy", "-c:a:1", "libopus", "-c:s", "srt",
        "-metadata", "title=映画 “Badut”",
        mkv
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

    def video_hash(path):
        return subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-map", "0:v", "-f", "streamhash", "-"],
            stdout=subprocess.PIPE, check=True
        ).stdout

    out_remux = os.path.join(test_dir, "film(converted).mp4")
    remux_res = await CompressionJob("test_remux", mkv, out_remux, preset="remux").run()
    assert remux_res["success"] is True, remux_res
    codecs = [s["codec"] for s in remux_res["probe"]["streams"]]
    print(f"Remux streams: {codecs}")
    assert codecs == ["h264", "aac", "aac", "mov_text"]
    assert video_hash(mkv) == video_hash(out_remux)

    bad_ext = await CompressionJob("test_remux_ext", mkv, os.path.join(test_dir, "out.mkv"), preset="remux").run()
    assert bad_ext["success"] is False and ".mp4" in bad_ext["error"]
    try:
        compressor.build_ffmpeg_remux_cmd("in.mkv", "out.mp4", [
            {"index": 0, "type": "video", "codec": "vp8", "channels": 0, "is_cover": False}
        ])
        assert False, "vp8 should be rejected"
    except ValueError:
        pass

    # Clean up test videos
    shutil.rmtree(test_dir, ignore_errors=True)
    print("\n[SUCCESS] ALL PIPELINE TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    asyncio.run(run_tests())
