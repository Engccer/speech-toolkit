"""Cohere Transcribe 2 로컬 전사 + pyannote 화자 분리 (API 키·비용 없음).

사용:
    python cohere_stt.py [입력파일] [--lang ko] [--model 2.0|nano] [--mode verbatim|clean]
                         [--no-diarize] [--speakers N]

출력:
    [파일명]_cohere.txt (입력 파일과 같은 디렉토리). 화자 분리를 하면 화자가 바뀔 때
    `[화자 N]` 한 줄, 다음 줄에 그 화자의 발화를 적는다.

준비(별도 가상환경 권장, requirements.txt에 넣지 않는다):
    pip install "git+https://github.com/huggingface/transformers" torch numpy pyannote.audio
    ffmpeg 필요. Apple Silicon은 GPU(MPS), 그 밖은 CPU로 돈다(훨씬 느림).

화자 분리 모델은 환경변수 PYANNOTE_MODEL(로컬 폴더 또는 Hugging Face 저장소 id)로 바꾼다.
기본값은 로그인 없이 받는 pyannote-community/speaker-diarization-community-1이다.
"""

import os
import sys

SR = 16000
SEG = 600  # 10분 단위 순차 처리(메모리 상한). 모델은 35초 넘는 조각을 스스로 나눈다
SUPPORTED_EXTENSIONS = [".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".aiff", ".mp4", ".mov", ".avi", ".webm", ".mkv"]
DEFAULT_DIAR_MODEL = "pyannote-community/speaker-diarization-community-1"


def parse_args(argv=None):
    import argparse

    p = argparse.ArgumentParser(description="Cohere Transcribe 2 로컬 STT (+pyannote 화자 분리)")
    p.add_argument("input_file", nargs="?", help="입력 오디오/비디오 파일 경로")
    p.add_argument("--lang", default="ko", help="전사 언어 코드 (기본 ko)")
    p.add_argument("--model", default="2.0", choices=["2.0", "nano"], help="2.0(2B, 정확) 또는 nano(450M, 3배 빠름)")
    p.add_argument("--mode", default="verbatim", choices=["verbatim", "clean"], help="clean은 추임새·반복을 걸러 낸다")
    p.add_argument("--no-diarize", action="store_true", help="화자 분리 없이 본문만 저장")
    p.add_argument("--speakers", type=int, help="화자 수를 알 때 고정(대개 자동이 더 낫다)")
    return p.parse_args(argv)


def assign_speakers(words, segs):
    """단어 [{w,s,e}]와 화자 구간 [{s,e,spk}] → [(화자 번호, [단어...])]. 화자 번호는 처음 말한 순서."""
    import bisect

    segs = sorted(segs, key=lambda x: x["s"])
    starts = [x["s"] for x in segs]
    order, blocks = {}, []

    def speaker_at(t):
        i = bisect.bisect_right(starts, t) - 1
        if i >= 0 and segs[i]["s"] <= t <= segs[i]["e"]:
            return segs[i]["spk"]
        # 구간 사이 무음이면 가장 가까운 구간의 화자
        cands = [segs[j] for j in (i, i + 1) if 0 <= j < len(segs)]
        return min(cands, key=lambda x: min(abs(x["s"] - t), abs(x["e"] - t)))["spk"] if cands else None

    for w in words:
        label = order.setdefault(speaker_at((w["s"] + w["e"]) / 2), len(order) + 1)
        if blocks and blocks[-1][0] == label:
            blocks[-1][1].append(w["w"])
        else:
            blocks.append((label, [w["w"]]))
    return blocks


def format_blocks(blocks):
    return "\n\n".join(f"[화자 {label}]\n" + " ".join(ws) for label, ws in blocks) + "\n"


def load_audio(path):
    import subprocess
    import numpy as np

    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(pcm, dtype=np.float32)


def transcribe(wav, args, device, want_words):
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    mid = "CohereLabs/cohere-transcribe-2.0" + ("-nano" if args.model == "nano" else "")
    proc = AutoProcessor.from_pretrained(mid)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        mid, dtype=torch.float16 if device == "mps" else torch.float32).to(device).eval()
    # 소음·무음 구간에서 같은 말을 수십 번 되풀이하며 실제 발언을 지우는 루프를 막는다
    gen = {"no_repeat_ngram_size": 6}
    total = len(wav) / SR
    parts, words = [], []
    for i in range(0, len(wav), SEG * SR):
        inp = proc.apply_transcription_request(wav[i:i + SEG * SR], language=args.lang,
                                               transcript_mode=args.mode).to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            if want_words:
                out = model.generate(**inp, **gen, return_alignment_logits=True)
                texts = proc.decode(out.sequences, skip_special_tokens=True)
                ts = proc.align_word_timestamps(texts, out.alignment_logits, inp["attention_mask"],
                                                language=args.lang, audio_chunk_index=inp["audio_chunk_index"])[0]
                off = i / SR
                words += [{"w": c["text"], "s": c["timestamp"][0] + off, "e": c["timestamp"][1] + off}
                          for c in ts["chunks"]]
            else:
                out = model.generate(**inp, **gen)
                parts.append(proc.decode(out, skip_special_tokens=True,
                                         audio_chunk_index=inp["audio_chunk_index"])[0].strip())
        print(f"  전사 {min(i / SR + SEG, total):.0f}/{total:.0f}초", flush=True)
    return parts, words


def diarize(wav, args, device):
    import torch
    from pyannote.audio import Pipeline

    pipe = Pipeline.from_pretrained(os.environ.get("PYANNOTE_MODEL", DEFAULT_DIAR_MODEL))
    pipe.to(torch.device(device))
    kw = {"num_speakers": args.speakers} if args.speakers else {}
    out = pipe({"waveform": torch.from_numpy(wav.copy()).unsqueeze(0), "sample_rate": SR}, **kw)
    return [{"s": t.start, "e": t.end, "spk": spk} for t, spk in out.exclusive_speaker_diarization]


def find_input_file():
    import glob

    for ext in SUPPORTED_EXTENSIONS:
        files = glob.glob(f"*{ext}")
        if files:
            return files[0]
    return None


def main(argv=None):
    args = parse_args(argv)
    path = args.input_file or find_input_file()
    if not path or not os.path.isfile(path):
        print(f"입력 파일이 없습니다: {path or '(현재 폴더에 지원 파일 없음)'}")
        return 1
    if os.path.splitext(path)[1].lower() not in SUPPORTED_EXTENSIONS:
        print(f"지원 형식: {', '.join(SUPPORTED_EXTENSIONS)}")
        return 1
    out_path = os.path.splitext(path)[0] + "_cohere.txt"

    import time
    import torch

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    t0 = time.time()
    wav = load_audio(path)
    parts, words = transcribe(wav, args, device, want_words=not args.no_diarize)
    if args.no_diarize:
        text = "\n".join(parts) + "\n"
    else:
        print("  화자 분리 중", flush=True)
        text = format_blocks(assign_speakers(words, diarize(wav, args, device)))

    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, out_path)  # 실패하면 이전 출력은 그대로 남는다
    print(f"저장: {out_path} (오디오 {len(wav) / SR:.0f}초, 처리 {time.time() - t0:.0f}초, {device})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
