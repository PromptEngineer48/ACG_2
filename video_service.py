"""
Video Assembly Service (v2 — style and codec from config)
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from ..config.loader import RuntimeConfig
from ..utils.models import AudioChunk, VisualAsset

logger = logging.getLogger(__name__)


class VideoAssemblyService:
    def __init__(self, cfg: RuntimeConfig):
        self.cfg = cfg
        self.temp_dir = Path(cfg.temp_dir) / "assembly"
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir = Path(cfg.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    async def assemble(self, audio_chunks: list[AudioChunk], visual_assets: list[VisualAsset], output_stem: str) -> Path:
        logger.info("[Video] Assembling")
        narration = await self._concat_audio(audio_chunks)
        total_dur = sum(c.duration_seconds for c in audio_chunks)
        video_track = await self._build_video_track(visual_assets, total_dur)
        mixed_audio = await self._mix_audio(narration, total_dur)
        out = self.output_dir / f"{output_stem}.mp4"
        await self._mux(video_track, mixed_audio, out)
        actual = await self._duration(out)
        drift = abs(actual - total_dur)
        logger.info(f"[Video] Done: {out} | {actual:.1f}s (drift: {drift:.2f}s)")
        if self.cfg.quality_checks_enabled and drift > self.cfg.max_sync_drift_sec:
            logger.warning(f"[Video] Sync drift {drift:.2f}s exceeds threshold {self.cfg.max_sync_drift_sec}s")
        return out

    async def _concat_audio(self, chunks):
        out = self.temp_dir / "narration.mp3"
        if out.exists():
            return out
        lst = self.temp_dir / "audio_list.txt"
        lst.write_text("\n".join(f"file '{c.audio_path.resolve()}'" for c in chunks))
        await self._ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)])
        return out

    async def _build_video_track(self, assets, total_dur):
        out = self.temp_dir / "video_track.mp4"
        if out.exists():
            return out
        if not assets:
            return await self._black(total_dur, out)
        clips = []
        for i, a in enumerate(assets):
            dur = max(a.display_end - a.display_start, 1.0)
            clips.append((await self._img_to_clip(a.file_path, dur, i), dur))
        concat = await self._xfade(clips)
        await self._trim_pad(concat, total_dur, out)
        return out

    async def _img_to_clip(self, img_path, duration, idx):
        out = self.temp_dir / f"clip_{idx:04d}.mp4"
        if out.exists():
            return out
        w, h = self.cfg.canvas_width, self.cfg.canvas_height
        style = self.cfg.video_style
        if style.get("ken_burns", True):
            zoom = style.get("ken_burns_zoom", 0.0004)
            vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
                  f"zoompan=z='min(zoom+{zoom},1.05)':d={int(duration*self.cfg.fps)}:s={w}x{h}:fps={self.cfg.fps}")
        else:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
        await self._ffmpeg(["-loop", "1", "-framerate", str(self.cfg.fps), "-i", str(img_path),
                            "-vf", vf, "-t", str(duration), "-c:v", self.cfg.video_codec,
                            "-preset", self.cfg.ffmpeg_preset, "-pix_fmt", "yuv420p", str(out)])
        return out

    async def _xfade(self, clips):
        out = self.temp_dir / "clips_concat.mp4"
        if out.exists():
            return out
        if len(clips) == 1:
            shutil.copy(clips[0][0], out)
            return out
        td = self.cfg.transition_duration
        tt = self.cfg.transition_type
        inputs = sum([["-i", str(p)] for p, _ in clips], [])
        parts, prev, cum = [], "[0:v]", 0.0
        for i in range(1, len(clips)):
            cum += clips[i-1][1] - td
            nxt = f"[xf{i}]" if i < len(clips) - 1 else "[vout]"
            parts.append(f"{prev}[{i}:v]xfade=transition={tt}:duration={td}:offset={cum:.3f}{nxt}")
            prev = f"[xf{i}]"
        await self._ffmpeg(inputs + ["-filter_complex", ";".join(parts), "-map", "[vout]",
                                     "-c:v", self.cfg.video_codec, "-preset", self.cfg.ffmpeg_preset,
                                     "-pix_fmt", "yuv420p", str(out)])
        return out

    async def _black(self, dur, out):
        w, h = self.cfg.canvas_width, self.cfg.canvas_height
        await self._ffmpeg(["-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={self.cfg.fps}",
                            "-t", str(dur), "-c:v", self.cfg.video_codec, "-pix_fmt", "yuv420p", str(out)])
        return out

    async def _trim_pad(self, src, target, out):
        actual = await self._duration(src)
        if abs(actual - target) < 0.1:
            shutil.copy(src, out)
            return
        if actual > target:
            await self._ffmpeg(["-i", str(src), "-t", str(target), "-c", "copy", str(out)])
        else:
            await self._ffmpeg(["-i", str(src), "-vf", f"tpad=stop_mode=clone:stop_duration={target - actual}",
                                "-c:v", self.cfg.video_codec, "-pix_fmt", "yuv420p", str(out)])

    async def _mix_audio(self, narration, duration):
        out = self.temp_dir / "audio_mixed.aac"
        if out.exists():
            return out
        if self.cfg.bg_music_enabled and self.cfg.bg_music_path and Path(self.cfg.bg_music_path).exists():
            vol = self.cfg.bg_music_volume
            fi = self.cfg._raw["video"]["background_music"].get("fade_in_sec", 2)
            fo = self.cfg._raw["video"]["background_music"].get("fade_out_sec", 3)
            await self._ffmpeg([
                "-i", str(narration), "-stream_loop", "-1", "-i", self.cfg.bg_music_path,
                "-filter_complex",
                f"[1:a]volume={vol},atrim=duration={duration},afade=in:st=0:d={fi},afade=out:st={duration-fo}:d={fo}[music];"
                f"[0:a][music]amix=inputs=2:duration=first[aout]",
                "-map", "[aout]", "-c:a", self.cfg.audio_codec, "-b:a", self.cfg.audio_bitrate, str(out),
            ])
        else:
            await self._ffmpeg(["-i", str(narration), "-c:a", self.cfg.audio_codec, "-b:a", self.cfg.audio_bitrate, str(out)])
        return out

    async def _mux(self, video, audio, out):
        await self._ffmpeg(["-i", str(video), "-i", str(audio), "-map", "0:v", "-map", "1:a",
                            "-c:v", "copy", "-c:a", "copy", "-shortest", str(out)])

    async def _ffmpeg(self, args):
        cmd = ["ffmpeg", "-y"] + args
        logger.debug(f"[Video] {' '.join(cmd[:8])}...")
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg failed:\n{stderr.decode()[-2000:]}")

    @staticmethod
    async def _duration(path):
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        try:
            return float(stdout.decode().strip())
        except ValueError:
            return 0.0
